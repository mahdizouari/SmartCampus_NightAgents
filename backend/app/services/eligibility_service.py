"""Deterministic Eligibility Rule Engine (1.3_Gatekeeper) & Compatibility Scoring (1.5_Advisor).

SA-79 (GitHub Issue #82) — Deterministic code component (NOT an LLM admission decider):
1. ``1.3_Gatekeeper`` evaluates hard prerequisites read strictly from PostgreSQL catalog
   tables (``core.program`` and ``core.program_prerequisite`` — zero invented rules) and
   returns ``ELIGIBLE``, ``CONDITIONAL_REVIEW``, or ``INELIGIBLE`` with exact rule citations.
2. ``1.5_Advisor`` (``score_compatibilite()``) computes a transparent, reproducible ``0–100``
   compatibility score weighted by subject grades/coefficients, general average, declared
   domain interests, and eligibility alignment, ranking the top 2–3 recommended tracks.

Governance (Non-Negotiable):
- Humans decide admissions (HITL): this engine NEVER returns ``ADMITTED``, ``WAITLIST``,
  or ``REJECTED``. Final decisions belong exclusively to the human **NAU Responsable**.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Sequence

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Program, ProgramPrerequisite
from app.models.users import CandidateProfile, DeclaredGrade
from app.schemas.eligibility import (
    CriterionScoreBreakdown,
    EligibilityEvaluationRequest,
    EligibilityEvaluationResponse,
    EligibilityVerdict,
    EntryTrack,
    ProgramCompatibilityRecommendation,
    ProgramGatekeeperResult,
    RuleCheckResult,
    SubjectGradeInput,
    SubjectMatchDetail,
)

# ---------------------------------------------------------------------------
# Canonical Taxonomies & Weights (Deterministic, Zero Demographic Bias)
# ---------------------------------------------------------------------------

ALL_BAC_SECTIONS: tuple[str, ...] = (
    "MATH",
    "SCIENCES_EXP",
    "INFORMATIQUE",
    "TECHNIQUE",
    "ECONOMIE_GESTION",
    "LETTRES",
    "SPORT",
)
SCIENTIFIC_BAC_SECTIONS: tuple[str, ...] = (
    "MATH",
    "SCIENCES_EXP",
    "INFORMATIQUE",
    "TECHNIQUE",
)
GENERAL_BUSINESS_BAC_SECTIONS: tuple[str, ...] = (
    "ECONOMIE_GESTION",
    "MATH",
    "SCIENCES_EXP",
    "INFORMATIQUE",
    "TECHNIQUE",
    "LETTRES",
)

# Borderline tolerance below PostgreSQL min_average -> CONDITIONAL_REVIEW (human check)
BORDERLINE_AVERAGE_MARGIN = 1.0

# Transparent 1.5_Advisor criterion weights (sum == 1.00)
WEIGHT_SUBJECT_ALIGNMENT = 0.40
WEIGHT_GENERAL_AVERAGE = 0.25
WEIGHT_DOMAIN_INTERESTS = 0.25
WEIGHT_ELIGIBILITY_ALIGNMENT = 0.10

# Subject domain relevance profiles (multiplier applied to candidate subject grades)
_DOMAIN_SUBJECT_WEIGHTS: dict[str, dict[str, float]] = {
    "cs_ai": {
        "CS": 3.0,
        "MATH": 2.5,
        "PHYSICS": 1.5,
        "ENGLISH": 1.2,
        "FRENCH": 1.0,
        "TECH": 1.2,
        "SCIENCES": 1.0,
    },
    "engineering": {
        "MATH": 3.0,
        "PHYSICS": 2.5,
        "TECH": 2.2,
        "CS": 1.5,
        "SCIENCES": 1.2,
        "ENGLISH": 1.0,
        "FRENCH": 1.0,
    },
    "business": {
        "ECONOMICS": 2.8,
        "MANAGEMENT": 3.0,
        "MATH": 2.0,
        "FRENCH": 1.4,
        "ENGLISH": 1.5,
        "CS": 1.0,
    },
    "architecture": {
        "ARTS": 3.0,
        "MATH": 2.2,
        "PHYSICS": 2.0,
        "TECH": 1.8,
        "FRENCH": 1.4,
        "ENGLISH": 1.0,
    },
}

# Multilingual interest keyword dictionary (FR / EN / Arabic / Derja / Arabizi -> catalog terms)
_IA_TERMS: tuple[str, ...] = (
    "intelligence artificielle",
    "ia",
    "ai",
    "machine learning",
    "deep learning",
    "dsia",
    "sdia",
    "data",
)
_DATA_TERMS: tuple[str, ...] = (
    "data",
    "donnees",
    "dsia",
    "sdia",
    "decisionnelle",
    "analytics",
    "statistique",
)
_LOGICIEL_TERMS: tuple[str, ...] = (
    "logiciel",
    "glid",
    "developpement",
    "programmation",
    "web",
    "mobile",
    "applicative",
    "application",
)
_INFO_TERMS: tuple[str, ...] = (
    "informatique",
    "logiciel",
    "glid",
    "arsi",
    "dsia",
    "sdia",
    "systemes",
)
_RESEAUX_TERMS: tuple[str, ...] = (
    "reseaux",
    "arsi",
    "cloud",
    "systemes",
    "infrastructure",
    "cybersecurite",
    "securite",
)
_MECA_TERMS: tuple[str, ...] = ("mecanique", "cao", "mecatronique", "robotique", "fabrication")
_INDUS_TERMS: tuple[str, ...] = (
    "industriel",
    "logistique",
    "supply chain",
    "lean",
    "industrie",
    "optimisation",
)
_ENER_TERMS: tuple[str, ...] = (
    "energetique",
    "energie",
    "renouvelables",
    "solaire",
    "thermique",
    "environnement",
)
_CIVIL_TERMS: tuple[str, ...] = (
    "civil",
    "batiment",
    "btp",
    "structures",
    "geotechnique",
    "bim",
    "infrastructures",
)
_PREPA_TERMS: tuple[str, ...] = (
    "prepa",
    "preparatoire",
    "mathematiques",
    "physique",
    "scientifique",
)
_BUSINESS_TERMS: tuple[str, ...] = (
    "business",
    "affaires",
    "management",
    "entreprise",
    "entrepreneuriat",
    "strategie",
)
_MGMT_TERMS: tuple[str, ...] = (
    "management",
    "gestion",
    "affaires",
    "entreprise",
    "strategie",
    "leadership",
)
_FINANCE_TERMS: tuple[str, ...] = (
    "finance",
    "comptabilite",
    "audit",
    "fiscalite",
    "boursiers",
    "analyse financiere",
)
_MARKETING_TERMS: tuple[str, ...] = (
    "marketing",
    "digital",
    "communication",
    "seo",
    "brand",
    "commerce",
    "reseaux sociaux",
)
_ARCHI_TERMS: tuple[str, ...] = (
    "architecture",
    "architecte",
    "urbanisme",
    "bioclimatique",
    "patrimoine",
    "espace",
)
_DESIGN_TERMS: tuple[str, ...] = (
    "design",
    "interieur",
    "amenagement",
    "mobilier",
    "3d",
    "espace",
    "artistique",
)

_INTEREST_KEYWORDS: dict[str, tuple[str, ...]] = {
    # French & English
    "ia": _IA_TERMS,
    "ai": _IA_TERMS,
    "intelligence artificielle": _IA_TERMS,
    "data": _DATA_TERMS,
    "logiciel": _LOGICIEL_TERMS,
    "software": _LOGICIEL_TERMS,
    "developpement": _LOGICIEL_TERMS,
    "programmation": _LOGICIEL_TERMS,
    "coding": _LOGICIEL_TERMS,
    "dev": _LOGICIEL_TERMS,
    "informatique": _INFO_TERMS,
    "info": _INFO_TERMS,
    "reseaux": _RESEAUX_TERMS,
    "cybersecurite": ("cybersecurite", "securite", "reseaux", "arsi", "systemes"),
    "security": ("cybersecurite", "securite", "reseaux", "arsi"),
    "cyber": _RESEAUX_TERMS,
    "mecanique": _MECA_TERMS,
    "industriel": _INDUS_TERMS,
    "energetique": _ENER_TERMS,
    "civil": _CIVIL_TERMS,
    "prepa": _PREPA_TERMS,
    "business": _BUSINESS_TERMS,
    "management": _MGMT_TERMS,
    "gestion": ("gestion", "management", "finance", "comptabilite", "entreprise", "affaires"),
    "finance": _FINANCE_TERMS,
    "marketing": _MARKETING_TERMS,
    "architecture": _ARCHI_TERMS,
    "archi": _ARCHI_TERMS,
    "design": _DESIGN_TERMS,
    # Modern Standard Arabic & Tunisian Derja (folded: أإآٱ->ا, ى->ي, ة->ه)
    "ذكاء اصطناعي": _IA_TERMS,
    "ذكا اصطناعي": _IA_TERMS,
    "علم البيانات": _DATA_TERMS,
    "بيانات": _DATA_TERMS,
    "داتا": _DATA_TERMS,
    "برمجه": _LOGICIEL_TERMS,
    "تطوير البرمجيات": _LOGICIEL_TERMS,
    "هندسه برمجيات": _LOGICIEL_TERMS,
    "ديفلوبمون": _LOGICIEL_TERMS,
    "اعلاميه": _INFO_TERMS,
    "انفورماتيك": _INFO_TERMS,
    "كمبيوتر": _INFO_TERMS,
    "شبكات": _RESEAUX_TERMS,
    "امن سيبراني": _RESEAUX_TERMS,
    "ميكانيك": _MECA_TERMS,
    "روبوتيك": _MECA_TERMS,
    "صناعي": _INDUS_TERMS,
    "لوجستيك": _INDUS_TERMS,
    "طاقه": _ENER_TERMS,
    "طاقات متجدده": _ENER_TERMS,
    "مدني": _CIVIL_TERMS,
    "بناء": _CIVIL_TERMS,
    "تحضيري": _PREPA_TERMS,
    "بريبا": _PREPA_TERMS,
    "اعمال": _BUSINESS_TERMS,
    "اداره اعمال": _BUSINESS_TERMS,
    "بيزنس": _BUSINESS_TERMS,
    "اداره": _MGMT_TERMS,
    "تصرف": _MGMT_TERMS,
    "تسيير": _MGMT_TERMS,
    "ماليه": _FINANCE_TERMS,
    "محاسبه": _FINANCE_TERMS,
    "بنوك": _FINANCE_TERMS,
    "تسويق": _MARKETING_TERMS,
    "ماركتينغ": _MARKETING_TERMS,
    "عماره": _ARCHI_TERMS,
    "هندسه معماريه": _ARCHI_TERMS,
    "معمار": _ARCHI_TERMS,
    "تصميم": _DESIGN_TERMS,
    "تصميم داخلي": _DESIGN_TERMS,
    "ديكور": _DESIGN_TERMS,
    "ديزاين": _DESIGN_TERMS,
    # Tunisian Arabizi aliases
    "dhaka2 istina3i": _IA_TERMS,
    "thaka2 istina3i": _IA_TERMS,
    "bayanet": _DATA_TERMS,
    "barmaja": _LOGICIEL_TERMS,
    "e3lamiya": _INFO_TERMS,
    "i3lamiya": _INFO_TERMS,
    "informatik": _INFO_TERMS,
    "chabaket": _RESEAUX_TERMS,
    "ta9a": _ENER_TERMS,
    "bina2": _CIVIL_TERMS,
    "tahdhiri": _PREPA_TERMS,
    "a3mal": _BUSINESS_TERMS,
    "idaret a3mal": _BUSINESS_TERMS,
    "tasarof": _MGMT_TERMS,
    "maliya": _FINANCE_TERMS,
    "mouhasba": _FINANCE_TERMS,
    "taswi9": _MARKETING_TERMS,
    "taswik": _MARKETING_TERMS,
    "3imara": _ARCHI_TERMS,
    "mi3mariya": _ARCHI_TERMS,
    "tasmim": _DESIGN_TERMS,
}

_ARABIC_CHAR_MAP = str.maketrans(
    {
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ى": "ي",
        "ة": "ه",
        "ؤ": "و",
        "ئ": "ي",
        "\u0640": "",
    }
)

_VERDICT_PRIORITY: dict[EligibilityVerdict, int] = {
    "ELIGIBLE": 3,
    "CONDITIONAL_REVIEW": 2,
    "INELIGIBLE": 1,
}


# ---------------------------------------------------------------------------
# Pure Normalization & Catalog Rule Parsing Helpers
# ---------------------------------------------------------------------------


def _contains_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06ff" for ch in text)


def _fold_text(value: str | None) -> str:
    """Lowercase normalization preserving Arabic & Latin letters while stripping combining marks."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    normalized = stripped.translate(_ARABIC_CHAR_MAP)
    return re.sub(r"\s+", " ", normalized.lower()).strip()


def _keyword_matches(keyword: str, haystack: str) -> bool:
    kw = _fold_text(keyword)
    if not kw:
        return False
    if _contains_arabic(kw):
        # Arabic words often carry prefixes like "ال" or "و"; substring matching handles them
        if " " in kw or len(kw) >= 3:
            return kw in haystack
        return re.search(rf"\b{re.escape(kw)}\b", haystack) is not None
    if " " in kw:
        return kw in haystack
    return re.search(rf"\b{re.escape(kw)}\b", haystack) is not None


def _strip_arabic_definite_article(text: str) -> str:
    """Remove Arabic definite article prefix 'ال' on tokens of length >= 5 for phrase matching."""
    tokens = text.split()
    cleaned = [tok[2:] if tok.startswith("ال") and len(tok) >= 5 else tok for tok in tokens]
    return " ".join(cleaned)


def _resolve_interest_keywords(folded_interest: str) -> tuple[str, ...]:
    """Expand a FR/EN/Arabic/Derja/Arabizi interest string into official catalog keywords."""
    if folded_interest in _INTEREST_KEYWORDS:
        return _INTEREST_KEYWORDS[folded_interest]

    de_articled = (
        _strip_arabic_definite_article(folded_interest)
        if _contains_arabic(folded_interest)
        else folded_interest
    )
    if de_articled in _INTEREST_KEYWORDS:
        return _INTEREST_KEYWORDS[de_articled]

    expanded: list[str] = []
    for alias, terms in _INTEREST_KEYWORDS.items():
        alias_norm = (
            _strip_arabic_definite_article(alias) if _contains_arabic(alias) else alias
        )
        if _keyword_matches(alias, folded_interest) or (
            alias_norm != alias and _keyword_matches(alias_norm, de_articled)
        ) or _keyword_matches(alias, de_articled):
            for term in terms:
                if term not in expanded:
                    expanded.append(term)
    return tuple(expanded) if expanded else (folded_interest,)


def normalize_bac_section(raw_section: str | None) -> str | None:
    """Normalize a Tunisian Bac section (FR/EN/Arabic/Derja/Arabizi) to a canonical code."""
    folded = _fold_text(raw_section)
    if not folded:
        return None
    if any(
        k in folded
        for k in (
            "info",
            "informatique",
            "sc info",
            "sc. info",
            "اعلاميه",
            "انفورماتيك",
            "e3lamiya",
            "i3lamiya",
            "informatik",
        )
    ):
        return "INFORMATIQUE"
    if any(
        k in folded
        for k in (
            "eco",
            "gestion",
            "economie",
            "commerce",
            "اقتصاد",
            "تصرف",
            "تسيير",
            "i9tisad",
            "iktisad",
            "tasarof",
        )
    ):
        return "ECONOMIE_GESTION"
    if any(
        k in folded
        for k in (
            "tech",
            "technique",
            "technologie",
            "تقنيه",
            "تكنولوجيا",
            "تكنيك",
            "ti9niya",
            "tikniya",
        )
    ):
        return "TECHNIQUE"
    if (
        any(
            k in folded
            for k in (
                "math",
                "mathematique",
                "maths",
                "رياضيات",
                "riyadhiyat",
                "riyadhiyet",
                "riadhiet",
            )
        )
        or _keyword_matches("مات", folded)
        or folded in ("m", "bac m")
    ):
        return "MATH"
    if any(
        k in folded
        for k in (
            "science",
            "exp",
            "svt",
            "scientifique",
            "علوم",
            "تجريبيه",
            "سيونس",
            "3loum",
            "3ouloum",
        )
    ):
        return "SCIENCES_EXP"
    if any(
        k in folded for k in ("lettre", "litteraire", "arts", "اداب", "ادب", "adab", "edeb")
    ):
        return "LETTRES"
    if any(k in folded for k in ("sport", "رياضه", "سبور", "riyadha")):
        return "SPORT"
    return "OTHER"


def normalize_subject_name(raw_subject: str) -> str:
    """Normalize an academic subject label (FR/EN/Arabic/Derja/Arabizi) to a canonical category."""
    folded = _fold_text(raw_subject)
    if (
        any(
            k in folded
            for k in (
                "math",
                "algebre",
                "analyse",
                "probabilite",
                "statistique",
                "رياضيات",
                "جبر",
                "تحليل",
                "احصاء",
                "riyadhiyat",
                "riadhiet",
            )
        )
        or _keyword_matches("مات", folded)
    ):
        if "analyse financiere" not in folded and "تحليل مالي" not in folded:
            return "MATH"
    if any(
        k in folded
        for k in (
            "physique",
            "chimie",
            "mecanique",
            "thermodynamique",
            "optique",
            "فيزياء",
            "كيمياء",
            "فيزيك",
            "ميكانيك",
            "fizik",
        )
    ):
        return "PHYSICS"
    if any(
        k in folded
        for k in (
            "informatique",
            "algo",
            "prog",
            "base de donnees",
            "bases de donnees",
            "reseau",
            "systeme",
            "python",
            "java",
            "intelligence artificielle",
            "اعلاميه",
            "برمجه",
            "خوارزميات",
            "قواعد بيانات",
            "قواعد البيانات",
            "شبكات",
            "ذكاء اصطناعي",
            "انفورماتيك",
            "barmaja",
            "e3lamiya",
            "i3lamiya",
        )
    ) or any(
        _keyword_matches(tok, folded) for tok in ("info", "bdd", "web", "sti", "ia", "ai", "data")
    ):
        return "CS"
    if any(
        k in folded for k in ("economie", "macro", "micro", "اقتصاد", "i9tisad", "iktisad")
    ) or _keyword_matches("eco", folded):
        return "ECONOMICS"
    if any(
        k in folded
        for k in (
            "gestion",
            "comptab",
            "finance",
            "financiere",
            "marketing",
            "management",
            "تصرف",
            "تسيير",
            "محاسبه",
            "ماليه",
            "مالي",
            "تسويق",
            "اداره",
            "tasarof",
            "mouhasba",
            "maliya",
        )
    ):
        return "MANAGEMENT"
    if any(
        k in folded
        for k in (
            "techno",
            "technique",
            "electriq",
            "genie",
            "automatique",
            "تكنولوجيا",
            "تقنيه",
            "كهرباء",
            "كهربائيه",
            "ميكانيكيه",
            "ti9niya",
        )
    ) or _keyword_matches("cao", folded):
        return "TECH"
    if any(
        k in folded
        for k in (
            "dessin",
            "architecture",
            "design",
            "geometrie",
            "رسم",
            "فنون",
            "معماريه",
            "عماره",
            "تصميم",
            "ديزاين",
            "rasm",
            "3imara",
            "mi3mariya",
        )
    ) or any(_keyword_matches(tok, folded) for tok in ("art", "arts")):
        return "ARTS"
    if any(k in folded for k in ("anglais", "english", "انجليزيه", "انقليزيه")):
        return "ENGLISH"
    if any(k in folded for k in ("francais", "french", "فرنسيه")):
        return "FRENCH"
    if any(
        k in folded
        for k in (
            "biologie",
            "science",
            "علوم الحياه",
            "علوم طبيعيه",
            "احياء",
            "بيولوجيا",
            "علوم",
            "3loum",
        )
    ) or _keyword_matches("svt", folded):
        return "SCIENCES"
    return "OTHER"


def _is_incomplete_undergrad_level(current_diploma_level: str | None) -> bool:
    """Return True for in-progress undergraduate years (L1 / L2 / Bac+1) NOT yet Bac+3."""
    folded = _fold_text(current_diploma_level)
    if not folded:
        return False
    # Never flag completed Bac+3 / Master / Prepa diplomas as incomplete undergrad
    if any(
        k in folded
        for k in (
            "bac+3",
            "m1",
            "master",
            "prepa",
            "cpge",
            "concours",
            "passerelle",
            "تحضيري",
            "ماجستير",
            "ماستر",
        )
    ) or _keyword_matches("l3", folded):
        return False
    return (
        any(_keyword_matches(tok, folded) for tok in ("l1", "l2"))
        or any(
            phrase in folded
            for phrase in (
                "bac+1",
                "licence 1",
                "licence 2",
                "1ere annee",
                "2eme annee",
                "سنه اولي",
                "سنه ثانيه",
            )
        )
    )


def infer_entry_track(
    *,
    explicit_entry_track: EntryTrack | None,
    current_diploma_level: str | None,
    bac_section: str | None,
    diploma_specialty: str | None,
) -> EntryTrack:
    """Deterministically infer the candidate's entry track when not explicitly supplied."""
    if explicit_entry_track is not None:
        return explicit_entry_track

    # In-progress L1/L2 students hold a Baccalauréat (NOT a completed Bac+3 Licence)
    if _is_incomplete_undergrad_level(current_diploma_level):
        return "bac"

    level_folded = _fold_text(current_diploma_level)
    if level_folded:
        if any(
            k in level_folded for k in ("prepa", "cpge", "bac+2", "concours", "تحضيري", "بريبا")
        ):
            return "prepa"
        if any(
            k in level_folded
            for k in ("passerelle", "dut", "bts", "bac+3", "m1", "master", "ماجستير", "ماستر")
        ) or _keyword_matches("l3", level_folded):
            return "passerelle"
        if any(k in level_folded for k in ("licence", "bachelor", "اجازه")):
            return "licence"
        if any(k in level_folded for k in ("bac", "باك", "بكالوريا")):
            return "bac"

    if bac_section:
        return "bac"
    if diploma_specialty and any(
        k in _fold_text(diploma_specialty)
        for k in ("licence", "prepa", "master", "architecture", "اجازه", "عماره")
    ):
        return "passerelle"
    return "bac"


def parse_allowed_bac_sections(required_diploma: str) -> list[str]:
    """Deterministically parse allowed Tunisian Bac sections from PostgreSQL required_diploma."""
    folded = _fold_text(required_diploma)
    if not folded:
        return []

    if "toutes filieres scientifiques" in folded or "toutes sections scientifiques" in folded:
        return list(SCIENTIFIC_BAC_SECTIONS)
    if "toutes filieres" in folded or "toutes sections" in folded or "tout bac" in folded:
        return list(ALL_BAC_SECTIONS)
    if "general" in folded and ("economie" in folded or "gestion" in folded):
        return list(GENERAL_BUSINESS_BAC_SECTIONS)

    allowed: list[str] = []

    def _add(sec: str) -> None:
        if sec not in allowed:
            allowed.append(sec)

    if "economie" in folded or "gestion" in folded:
        _add("ECONOMIE_GESTION")
    if "math" in folded:
        _add("MATH")
    if "scientifique" in folded:
        for sec in ("MATH", "SCIENCES_EXP", "INFORMATIQUE"):
            _add(sec)
    elif "science" in folded and "sciences de gestion" not in folded:
        _add("SCIENCES_EXP")
    if "info" in folded:
        _add("INFORMATIQUE")
    if "tech" in folded:
        _add("TECHNIQUE")
    if "lettre" in folded:
        _add("LETTRES")
    if "sport" in folded:
        _add("SPORT")

    return allowed


def _derive_min_degree_level(prereqs: Sequence[ProgramPrerequisite], fallback_level: str) -> str:
    """Derive the minimum degree level required by a program from its PostgreSQL prerequisites."""
    tracks = {p.entry_track for p in prereqs}
    if "bac" in tracks:
        return "BAC"
    if "prepa" in tracks:
        return "BAC+2 (PREPA)"
    if "licence" in tracks or "passerelle" in tracks:
        return "BAC+3 (LICENCE)"
    if fallback_level in ("licence", "prepa"):
        return "BAC"
    return "BAC+3 (LICENCE)"


def _classify_program_domain(program: Program) -> str:
    """Map an official Program record to its academic subject weight profile."""
    blob = _fold_text(f"{program.code} {program.title} {program.degree_title}")
    if program.school_code == "isb" or any(
        k in blob for k in ("business", "finance", "marketing", "management", "affaires", "gestion")
    ):
        return "business"
    if program.school_code == "isa" or any(k in blob for k in ("archi", "design")):
        return "architecture"
    if any(
        k in blob
        for k in ("glid", "arsi", "dsia", "sdia", "informatique", "logiciel", "data", "reseaux")
    ):
        return "cs_ai"
    return "engineering"


def _classify_specialty_family(text: str | None) -> set[str]:
    """Identify high-level academic specialty families for passerelle/licence matching."""
    folded = _fold_text(text)
    if not folded:
        return set()
    families: set[str] = set()
    if any(
        k in folded
        for k in (
            "informatique",
            "logiciel",
            "reseau",
            "cyber",
            "glid",
            "sdia",
            "dsia",
            "arsi",
            "intelligence artificielle",
            "اعلاميه",
            "برمجه",
            "ذكاء اصطناعي",
            "شبكات",
            "barmaja",
            "e3lamiya",
        )
    ) or any(_keyword_matches(tok, folded) for tok in ("info", "data", "ia", "ai")):
        families.add("INFO_DATA")
    if (
        any(k in folded for k in ("math", "physique", "statistique", "prepa", "رياضيات", "فيزياء"))
        or any(_keyword_matches(tok, folded) for tok in ("mp", "pc"))
        or (
            "science" in folded
            and "sciences de gestion" not in folded
            and "sciences economiques" not in folded
            and "sciences de l'informatique" not in folded
            and "sciences informatiques" not in folded
        )
    ):
        families.add("MATH_SCI")
    if any(
        k in folded
        for k in (
            "gestion",
            "economie",
            "finance",
            "marketing",
            "business",
            "management",
            "comptab",
            "تصرف",
            "تسيير",
            "اقتصاد",
            "ماليه",
            "اداره",
            "محاسبه",
            "تسويق",
            "tasarof",
            "maliya",
        )
    ):
        families.add("BUSINESS_ECO")
    if any(
        k in folded
        for k in ("archi", "design", "urbanisme", "عماره", "معماريه", "تصميم", "3imara")
    ):
        families.add("ARCHI_DESIGN")
    if any(
        k in folded
        for k in (
            "mecanique",
            "industriel",
            "civil",
            "energetique",
            "electriq",
            "tech",
            "ميكانيك",
            "مدنيه",
            "طاقيه",
            "صناعيه",
            "كهربائيه",
        )
    ) or _keyword_matches("pt", folded):
        families.add("ENG_TECH")
    return families


def _compute_effective_average(
    general_average: float | None,
    subjects: Sequence[SubjectGradeInput],
) -> float | None:
    """Use explicit general_average if supplied, else compute weighted subject average."""
    if general_average is not None:
        return round(float(general_average), 2)
    if not subjects:
        return None
    total_weight = 0.0
    weighted_sum = 0.0
    for subj in subjects:
        w = float(subj.coefficient) if subj.coefficient is not None else 1.0
        weighted_sum += subj.normalized_grade_out_of_20() * w
        total_weight += w
    if total_weight <= 0.0:
        return None
    return round(weighted_sum / total_weight, 2)


# ---------------------------------------------------------------------------
# 1.3_Gatekeeper — Deterministic Prerequisite Evaluation
# ---------------------------------------------------------------------------


def _evaluate_single_prerequisite_row(
    program: Program,
    prereq: ProgramPrerequisite,
    *,
    entry_track: EntryTrack,
    bac_section: str | None,
    diploma_specialty: str | None,
    candidate_average: float | None,
    passerelle_eligible: bool,
    min_degree_level: str,
    current_diploma_level: str | None = None,
) -> tuple[EligibilityVerdict, list[RuleCheckResult], str]:
    """Evaluate one PostgreSQL ProgramPrerequisite row deterministically."""
    source_doc = prereq.source_document or program.source_document
    checks: list[RuleCheckResult] = []
    has_hard_failure = False
    has_conditional = False

    # 1. Entry track & minimum degree level check
    incomplete_undergrad = _is_incomplete_undergrad_level(current_diploma_level)
    if incomplete_undergrad and prereq.entry_track in ("licence", "passerelle"):
        has_hard_failure = True
        checks.append(
            RuleCheckResult(
                rule_name="min_degree_level",
                passed=False,
                expected="BAC+3 (LICENCE)",
                actual=current_diploma_level or entry_track,
                detail=(
                    f"Le niveau en cours '{current_diploma_level}' ne correspond pas à un "
                    f"diplôme Bac+3 validé requis pour '{prereq.required_diploma}'."
                ),
                source_document=source_doc,
            )
        )
        return "INELIGIBLE", checks, checks[0].detail

    candidate_degree_label = (
        "BAC"
        if entry_track == "bac"
        else ("BAC+2 (PREPA)" if entry_track == "prepa" else "BAC+3 (LICENCE/PASSERELLE)")
    )
    checks.append(
        RuleCheckResult(
            rule_name="entry_track",
            passed=True,
            expected=prereq.entry_track,
            actual=entry_track,
            detail=f"Voie d'accès '{prereq.entry_track}' compatible ({prereq.required_diploma}).",
            source_document=source_doc,
        )
    )
    checks.append(
        RuleCheckResult(
            rule_name="min_degree_level",
            passed=True,
            expected=min_degree_level,
            actual=candidate_degree_label,
            detail=(
                f"Niveau académique '{candidate_degree_label}' compatible avec le minimum "
                f"requis '{min_degree_level}'."
            ),
            source_document=source_doc,
        )
    )

    if entry_track in ("passerelle", "licence"):
        checks.append(
            RuleCheckResult(
                rule_name="passerelle_eligible",
                passed=passerelle_eligible,
                expected="passerelle / licence disponible",
                actual="passerelle autorisée" if passerelle_eligible else "non autorisée",
                detail=(
                    f"Passerelle / accès Bac+3 disponible : {prereq.required_diploma}."
                    if passerelle_eligible
                    else "Ce programme ne propose pas de voie passerelle/licence."
                ),
                source_document=source_doc,
            )
        )

    # 2. Allowed Bac sections (for bac entry track)
    allowed_sections = (
        parse_allowed_bac_sections(prereq.required_diploma)
        if prereq.entry_track == "bac"
        else []
    )
    if prereq.entry_track == "bac" and allowed_sections:
        if bac_section is None:
            has_conditional = True
            checks.append(
                RuleCheckResult(
                    rule_name="allowed_bac_sections",
                    passed=None,
                    expected=", ".join(allowed_sections),
                    actual="non renseignée",
                    detail=(
                        f"Section Bac requise ({prereq.required_diploma}) non renseignée — "
                        "revue requise."
                    ),
                    source_document=source_doc,
                )
            )
        elif bac_section in allowed_sections:
            checks.append(
                RuleCheckResult(
                    rule_name="allowed_bac_sections",
                    passed=True,
                    expected=", ".join(allowed_sections),
                    actual=bac_section,
                    detail=(
                        f"Section Bac '{bac_section}' acceptée par la règle officielle "
                        f"({prereq.required_diploma})."
                    ),
                    source_document=source_doc,
                )
            )
        else:
            has_hard_failure = True
            checks.append(
                RuleCheckResult(
                    rule_name="allowed_bac_sections",
                    passed=False,
                    expected=", ".join(allowed_sections),
                    actual=bac_section,
                    detail=(
                        f"Section Bac '{bac_section}' non éligible : "
                        f"requis '{prereq.required_diploma}'."
                    ),
                    source_document=source_doc,
                )
            )

    # 3. Diploma specialty alignment (for passerelle / licence tracks)
    if prereq.entry_track in ("passerelle", "licence"):
        req_folded = _fold_text(prereq.required_diploma)
        required_families = _classify_specialty_family(prereq.required_diploma)
        is_broad_equiv = "equivalent" in req_folded and not required_families
        if required_families and not is_broad_equiv:
            cand_families = _classify_specialty_family(diploma_specialty)
            if not diploma_specialty:
                has_conditional = True
                checks.append(
                    RuleCheckResult(
                        rule_name="diploma_specialty",
                        passed=None,
                        expected=prereq.required_diploma,
                        actual="spécialité non renseignée",
                        detail=(
                            f"Spécialité Bac+3 non précisée pour vérifier "
                            f"'{prereq.required_diploma}' (étude de dossier requise)."
                        ),
                        source_document=source_doc,
                    )
                )
            elif cand_families & required_families:
                checks.append(
                    RuleCheckResult(
                        rule_name="diploma_specialty",
                        passed=True,
                        expected=prereq.required_diploma,
                        actual=diploma_specialty,
                        detail=(
                            f"Spécialité '{diploma_specialty}' compatible avec "
                            f"'{prereq.required_diploma}'."
                        ),
                        source_document=source_doc,
                    )
                )
            elif "equivalent" in req_folded and (
                "MATH_SCI" in cand_families or "ENG_TECH" in cand_families
            ):
                has_conditional = True
                checks.append(
                    RuleCheckResult(
                        rule_name="diploma_specialty",
                        passed=None,
                        expected=prereq.required_diploma,
                        actual=diploma_specialty,
                        detail=(
                            f"Spécialité '{diploma_specialty}' soumise à validation d'équivalence "
                            f"par le NAU Responsable ({prereq.required_diploma})."
                        ),
                        source_document=source_doc,
                    )
                )
            else:
                has_hard_failure = True
                checks.append(
                    RuleCheckResult(
                        rule_name="diploma_specialty",
                        passed=False,
                        expected=prereq.required_diploma,
                        actual=diploma_specialty,
                        detail=(
                            f"Spécialité '{diploma_specialty}' incompatible avec le prérequis "
                            f"'{prereq.required_diploma}'."
                        ),
                        source_document=source_doc,
                    )
                )

    # 4. Minimum average threshold from PostgreSQL core.program_prerequisite.min_average
    min_avg = float(prereq.min_average) if prereq.min_average is not None else None
    if min_avg is not None:
        if candidate_average is None:
            has_conditional = True
            checks.append(
                RuleCheckResult(
                    rule_name="min_average_threshold",
                    passed=None,
                    expected=f">= {min_avg:.2f}/20",
                    actual="non renseignée",
                    detail=(
                        f"Moyenne générale non fournie ; seuil indicatif requis : {min_avg:.2f}/20."
                    ),
                    source_document=source_doc,
                )
            )
        elif candidate_average >= min_avg:
            checks.append(
                RuleCheckResult(
                    rule_name="min_average_threshold",
                    passed=True,
                    expected=f">= {min_avg:.2f}/20",
                    actual=f"{candidate_average:.2f}/20",
                    detail=(
                        f"Moyenne {candidate_average:.2f}/20 >= seuil requis {min_avg:.2f}/20."
                    ),
                    source_document=source_doc,
                )
            )
        elif candidate_average >= max(0.0, min_avg - BORDERLINE_AVERAGE_MARGIN):
            has_conditional = True
            checks.append(
                RuleCheckResult(
                    rule_name="min_average_threshold",
                    passed=None,
                    expected=f">= {min_avg:.2f}/20",
                    actual=f"{candidate_average:.2f}/20",
                    detail=(
                        f"Moyenne {candidate_average:.2f}/20 proche du seuil {min_avg:.2f}/20 "
                        "(cas limite soumis à revue du NAU Responsable)."
                    ),
                    source_document=source_doc,
                )
            )
        else:
            has_hard_failure = True
            checks.append(
                RuleCheckResult(
                    rule_name="min_average_threshold",
                    passed=False,
                    expected=f">= {min_avg:.2f}/20",
                    actual=f"{candidate_average:.2f}/20",
                    detail=(
                        f"Moyenne {candidate_average:.2f}/20 inférieure au seuil requis "
                        f"{min_avg:.2f}/20."
                    ),
                    source_document=source_doc,
                )
            )
    else:
        has_conditional = True
        checks.append(
            RuleCheckResult(
                rule_name="min_average_threshold",
                passed=None,
                expected="étude de dossier (aucun seuil chiffré en base)",
                actual=f"{candidate_average:.2f}/20" if candidate_average is not None else "n/a",
                detail="Aucun seuil numérique fixé en base — décision soumise au NAU Responsable.",
                source_document=source_doc,
            )
        )

    # 5. Additional requirement note (e.g., mandatory interview mentioned in required_diploma)
    if "entretien" in _fold_text(prereq.required_diploma):
        checks.append(
            RuleCheckResult(
                rule_name="additional_requirement",
                passed=True,
                expected="Entretien d'admission requis",
                actual="Étape prévue par le parcours NAU",
                detail=f"Exigence complémentaire : {prereq.required_diploma}.",
                source_document=source_doc,
            )
        )

    if has_hard_failure:
        verdict: EligibilityVerdict = "INELIGIBLE"
        failed_details = [c.detail for c in checks if c.passed is False]
        reason = " ".join(failed_details)
    elif has_conditional:
        verdict = "CONDITIONAL_REVIEW"
        cond_details = [c.detail for c in checks if c.passed is None]
        reason = " ".join(cond_details)
    else:
        verdict = "ELIGIBLE"
        reason = (
            f"Éligible via la voie '{prereq.entry_track}' ({prereq.required_diploma})"
            + (f" — moyenne {candidate_average:.2f}/20 >= {min_avg:.2f}/20." if min_avg else ".")
        )

    return verdict, checks, reason


def evaluate_program_eligibility(
    program: Program,
    prereqs: Sequence[ProgramPrerequisite],
    *,
    entry_track: EntryTrack,
    bac_section: str | None,
    diploma_specialty: str | None,
    candidate_average: float | None,
    current_diploma_level: str | None = None,
) -> ProgramGatekeeperResult:
    """1.3_Gatekeeper: Deterministically evaluate a single program against PostgreSQL rules."""
    min_degree_level = _derive_min_degree_level(prereqs, program.degree_level)
    passerelle_eligible = any(p.entry_track in ("passerelle", "licence") for p in prereqs)

    bac_prereqs = [p for p in prereqs if p.entry_track == "bac"]
    all_allowed_bac_sections: list[str] = []
    for bp in bac_prereqs:
        for sec in parse_allowed_bac_sections(bp.required_diploma):
            if sec not in all_allowed_bac_sections:
                all_allowed_bac_sections.append(sec)

    if not prereqs:
        return ProgramGatekeeperResult(
            program_id=program.id,
            program_code=program.code,
            program_title=program.title,
            school_code=program.school_code,
            degree_level=program.degree_level,
            verdict="CONDITIONAL_REVIEW",
            min_degree_level=min_degree_level,
            passerelle_eligible=False,
            allowed_bac_sections=[],
            rule_checks=[
                RuleCheckResult(
                    rule_name="entry_track",
                    passed=None,
                    expected="règle prérequis en base",
                    actual=entry_track,
                    detail=(
                        "Aucune règle prérequis structurée trouvée en base pour ce programme — "
                        "vérification requise par le NAU Responsable."
                    ),
                    source_document=program.source_document,
                )
            ],
            summary_reason="Prérequis non encore structurés en base — revue manuelle requise.",
            source_document=program.source_document,
        )

    # Match candidate's entry track against PostgreSQL ProgramPrerequisite rows
    if entry_track in ("passerelle", "licence"):
        compatible_prereqs = [p for p in prereqs if p.entry_track in ("passerelle", "licence")]
    else:
        compatible_prereqs = [p for p in prereqs if p.entry_track == entry_track]

    if not compatible_prereqs:
        supported_tracks = sorted({p.entry_track for p in prereqs})
        primary_source = prereqs[0].source_document or program.source_document
        if entry_track in ("passerelle", "licence"):
            rule = RuleCheckResult(
                rule_name="passerelle_eligible",
                passed=False,
                expected=f"voies acceptées : {', '.join(supported_tracks)}",
                actual=entry_track,
                detail=(
                    f"Le programme {program.code} ne propose pas d'admission passerelle/licence "
                    f"(voies officielles : {', '.join(supported_tracks)})."
                ),
                source_document=primary_source,
            )
        else:
            rule = RuleCheckResult(
                rule_name="min_degree_level",
                passed=False,
                expected=f"niveau minimum {min_degree_level} ({', '.join(supported_tracks)})",
                actual=entry_track,
                detail=(
                    f"Niveau requis '{min_degree_level}' non satisfait par la voie "
                    f"'{entry_track}' pour {program.code}."
                ),
                source_document=primary_source,
            )
        return ProgramGatekeeperResult(
            program_id=program.id,
            program_code=program.code,
            program_title=program.title,
            school_code=program.school_code,
            degree_level=program.degree_level,
            verdict="INELIGIBLE",
            allowed_bac_sections=all_allowed_bac_sections,
            min_degree_level=min_degree_level,
            passerelle_eligible=passerelle_eligible,
            rule_checks=[rule],
            summary_reason=rule.detail,
            source_document=primary_source,
        )

    # Evaluate each matching prerequisite row and keep the most favorable verdict
    best_tuple: tuple[
        int, float, EligibilityVerdict, ProgramPrerequisite, list[RuleCheckResult], str
    ] | None = None
    for pr in compatible_prereqs:
        verdict, checks, reason = _evaluate_single_prerequisite_row(
            program,
            pr,
            entry_track=entry_track,
            bac_section=bac_section,
            diploma_specialty=diploma_specialty,
            candidate_average=candidate_average,
            passerelle_eligible=passerelle_eligible,
            min_degree_level=min_degree_level,
            current_diploma_level=current_diploma_level,
        )
        passed_ratio = sum(1 for c in checks if c.passed is True) / max(1, len(checks))
        candidate_tuple = (_VERDICT_PRIORITY[verdict], passed_ratio, verdict, pr, checks, reason)
        if best_tuple is None or (candidate_tuple[0], candidate_tuple[1]) > (
            best_tuple[0],
            best_tuple[1],
        ):
            best_tuple = candidate_tuple

    assert best_tuple is not None
    _, _, best_verdict, best_pr, best_checks, best_reason = best_tuple
    best_min_avg = float(best_pr.min_average) if best_pr.min_average is not None else None

    return ProgramGatekeeperResult(
        program_id=program.id,
        program_code=program.code,
        program_title=program.title,
        school_code=program.school_code,
        degree_level=program.degree_level,
        verdict=best_verdict,
        matched_entry_track=best_pr.entry_track,
        matched_required_diploma=best_pr.required_diploma,
        min_average_threshold=best_min_avg,
        allowed_bac_sections=all_allowed_bac_sections,
        min_degree_level=min_degree_level,
        passerelle_eligible=passerelle_eligible,
        rule_checks=best_checks,
        summary_reason=best_reason,
        source_document=best_pr.source_document or program.source_document,
    )


# ---------------------------------------------------------------------------
# 1.5_Advisor — Transparent & Reproducible score_compatibilite()
# ---------------------------------------------------------------------------


def score_compatibilite(
    program: Program,
    gatekeeper: ProgramGatekeeperResult,
    *,
    general_average: float | None = None,
    subjects: Sequence[SubjectGradeInput] = (),
    interests: Sequence[str] = (),
    rank: int = 1,
) -> ProgramCompatibilityRecommendation:
    """1.5_Advisor: Compute reproducible 0–100 compatibility score with criterion breakdown."""
    domain = _classify_program_domain(program)
    domain_weights = _DOMAIN_SUBJECT_WEIGHTS[domain]

    # 1. Subject alignment (weight 0.40)
    subject_matches: list[SubjectMatchDetail] = []
    if subjects:
        weighted_grade_sum = 0.0
        total_weight = 0.0
        relevant_hits = 0

        for subj in subjects:
            norm_subj = normalize_subject_name(subj.subject_name)
            grade_20 = subj.normalized_grade_out_of_20()
            domain_w = domain_weights.get(norm_subj, 0.5)
            is_relevant = norm_subj in domain_weights
            if is_relevant:
                relevant_hits += 1
            cand_coeff = float(subj.coefficient) if subj.coefficient is not None else 1.0
            # Blend domain priority with official Tunisian subject coefficient
            effective_w = round(domain_w * (0.5 + 0.5 * min(cand_coeff, 4.0)), 3)
            weighted_grade_sum += grade_20 * effective_w
            total_weight += effective_w

            subject_matches.append(
                SubjectMatchDetail(
                    subject_name=subj.subject_name,
                    normalized_subject=norm_subj,
                    grade_out_of_20=grade_20,
                    effective_weight=effective_w,
                    relevant_to_program=is_relevant,
                )
            )

        weighted_avg_20 = weighted_grade_sum / total_weight if total_weight > 0 else 10.0
        # Slight affinity bonus (+5 pts max) when candidate explicitly provides key domain subjects
        affinity_bonus = min(5.0, relevant_hits * 1.5) if relevant_hits > 0 else -5.0
        subject_raw = round(max(0.0, min(100.0, weighted_avg_20 * 5.0 + affinity_bonus)), 2)
        subject_detail = (
            f"Moyenne pondérée par matières ({len(subjects)} matière(s), "
            f"{relevant_hits} clé(s) pour le domaine '{domain}') : {weighted_avg_20:.2f}/20."
        )
    elif general_average is not None:
        subject_raw = round(max(0.0, min(100.0, general_average * 5.0)), 2)
        subject_detail = (
            f"Notes par matière non détaillées ; estimation basée sur la moyenne générale "
            f"({general_average:.2f}/20)."
        )
    else:
        subject_raw = 60.0
        subject_detail = "Aucune note déclarée ; score neutre indicatif (60/100)."

    # 2. General average vs PostgreSQL prerequisite threshold (weight 0.25)
    min_avg = gatekeeper.min_average_threshold
    if general_average is not None and min_avg is not None:
        delta = general_average - min_avg
        abs_score = max(0.0, min(100.0, general_average * 5.0))
        if delta >= 0:
            margin_score = min(100.0, 75.0 + delta * 5.0)
            avg_raw = round(0.70 * abs_score + 0.30 * margin_score, 2)
        else:
            penalty_score = max(0.0, 70.0 + delta * 20.0)
            avg_raw = round(0.50 * abs_score + 0.50 * penalty_score, 2)
        avg_detail = (
            f"Moyenne {general_average:.2f}/20 comparée au seuil indicatif {min_avg:.2f}/20 "
            f"(écart {delta:+.2f} pts)."
        )
    elif general_average is not None:
        avg_raw = round(max(0.0, min(100.0, general_average * 5.0)), 2)
        avg_detail = f"Moyenne générale {general_average:.2f}/20 (sans seuil chiffré en base)."
    else:
        avg_raw = 55.0
        avg_detail = "Moyenne générale non renseignée ; score neutre indicatif (55/100)."

    # 3. Declared domain interests alignment (weight 0.25)
    cleaned_interests = [_fold_text(i) for i in interests if _fold_text(i)]
    if cleaned_interests:
        title_blob = _fold_text(f"{program.code} {program.title} {program.degree_title}")
        full_blob = _fold_text(
            f"{program.code} {program.title} {program.degree_title} {program.description}"
        )
        per_interest: list[float] = []
        matched_labels: list[str] = []
        for interest in cleaned_interests:
            keywords = _resolve_interest_keywords(interest)
            title_hits = sum(1 for kw in keywords if _keyword_matches(kw, title_blob))
            body_hits = sum(1 for kw in keywords if _keyword_matches(kw, full_blob))
            if title_hits > 0:
                per_interest.append(min(100.0, 90.0 + min(10.0, title_hits * 5.0)))
                matched_labels.append(interest)
            elif body_hits > 0:
                per_interest.append(min(88.0, 72.0 + min(16.0, body_hits * 4.0)))
                matched_labels.append(interest)
            else:
                per_interest.append(35.0)
        interest_raw = round(sum(per_interest) / len(per_interest), 2)
        interest_detail = (
            f"Intérêts alignés : {', '.join(matched_labels)}."
            if matched_labels
            else (
                "Faible correspondance lexicale avec les intérêts déclarés "
                f"({', '.join(cleaned_interests)})."
            )
        )
    else:
        interest_raw = 65.0
        interest_detail = "Aucun centre d'intérêt déclaré ; score neutre indicatif (65/100)."

    # 4. Eligibility alignment (weight 0.10)
    if gatekeeper.verdict == "ELIGIBLE":
        elig_raw = 100.0
        elig_detail = "Tous les prérequis vérifiés sont satisfaits (ELIGIBLE)."
    elif gatekeeper.verdict == "CONDITIONAL_REVIEW":
        elig_raw = 60.0
        elig_detail = "Éligibilité conditionnelle soumise à validation NAU Responsable."
    else:
        elig_raw = 0.0
        elig_detail = "Prérequis bloquants non satisfaits (INELIGIBLE)."

    breakdown = [
        CriterionScoreBreakdown(
            criterion="subject_alignment",
            weight=WEIGHT_SUBJECT_ALIGNMENT,
            raw_score=subject_raw,
            weighted_points=round(subject_raw * WEIGHT_SUBJECT_ALIGNMENT, 2),
            detail=subject_detail,
        ),
        CriterionScoreBreakdown(
            criterion="general_average",
            weight=WEIGHT_GENERAL_AVERAGE,
            raw_score=avg_raw,
            weighted_points=round(avg_raw * WEIGHT_GENERAL_AVERAGE, 2),
            detail=avg_detail,
        ),
        CriterionScoreBreakdown(
            criterion="domain_interests",
            weight=WEIGHT_DOMAIN_INTERESTS,
            raw_score=interest_raw,
            weighted_points=round(interest_raw * WEIGHT_DOMAIN_INTERESTS, 2),
            detail=interest_detail,
        ),
        CriterionScoreBreakdown(
            criterion="eligibility_alignment",
            weight=WEIGHT_ELIGIBILITY_ALIGNMENT,
            raw_score=elig_raw,
            weighted_points=round(elig_raw * WEIGHT_ELIGIBILITY_ALIGNMENT, 2),
            detail=elig_detail,
        ),
    ]

    total_score = round(
        max(0.0, min(100.0, sum(item.weighted_points for item in breakdown))),
        1,
    )

    # Concise French explanation grounded in deterministic scores
    top_subjects = sorted(
        (m for m in subject_matches if m.relevant_to_program),
        key=lambda m: m.grade_out_of_20,
        reverse=True,
    )[:2]
    explanation_parts = [
        f"Score de compatibilité {total_score}/100 ({gatekeeper.verdict}).",
        gatekeeper.summary_reason,
    ]
    if top_subjects:
        subj_str = ", ".join(f"{m.subject_name} ({m.grade_out_of_20}/20)" for m in top_subjects)
        explanation_parts.append(f"Points forts matières : {subj_str}.")

    return ProgramCompatibilityRecommendation(
        rank=rank,
        program_id=program.id,
        program_code=program.code,
        program_title=program.title,
        school_code=program.school_code,
        degree_level=program.degree_level,
        degree_title=program.degree_title,
        duration_years=program.duration_years,
        eligibility_verdict=gatekeeper.verdict,
        compatibility_score=total_score,
        score_breakdown=breakdown,
        subject_matches=subject_matches,
        explanation=" ".join(explanation_parts),
        source_document=gatekeeper.source_document,
    )


# ---------------------------------------------------------------------------
# End-to-End Orchestrator (PostgreSQL Catalog + Optional Candidate Profile)
# ---------------------------------------------------------------------------


def extract_interests_from_profile_facts(facts: dict[str, object]) -> list[str]:
    """Extract declared interests from CandidateProfile.facts (plural lists & singular strings)."""
    extracted: list[str] = []
    for key in ("interests", "interets", "interest", "interet"):
        raw = facts.get(key)
        if isinstance(raw, list):
            for item in raw:
                cleaned = str(item).strip()
                if cleaned and cleaned not in extracted:
                    extracted.append(cleaned)
        elif isinstance(raw, str):
            for part in re.split(r"[,;/]+", raw):
                cleaned = part.strip()
                if cleaned and cleaned not in extracted:
                    extracted.append(cleaned)
    return extracted


async def _hydrate_from_candidate_db(
    db: AsyncSession,
    candidate_id: uuid.UUID,
    payload: EligibilityEvaluationRequest,
) -> tuple[str | None, str | None, str | None, float | None, list[SubjectGradeInput], list[str]]:
    """Merge persisted CandidateProfile & DeclaredGrade rows with explicit request overrides."""
    profile_res = await db.execute(
        select(CandidateProfile).where(CandidateProfile.candidate_id == candidate_id)
    )
    profile = profile_res.scalar_one_or_none()

    grades_res = await db.execute(
        select(DeclaredGrade).where(DeclaredGrade.candidate_id == candidate_id)
    )
    db_grades = list(grades_res.scalars().all())

    diploma_level = payload.current_diploma_level
    bac_section = payload.bac_section
    diploma_specialty = payload.diploma_specialty
    general_avg = payload.general_average
    interests = list(payload.interests)

    if profile is not None:
        facts = profile.facts if isinstance(profile.facts, dict) else {}
        if not diploma_level:
            diploma_level = profile.current_education_level or facts.get("diploma_level")
        if not bac_section:
            bac_section = facts.get("bac_section") or (
                profile.current_specialty
                if diploma_level
                and any(k in _fold_text(diploma_level) for k in ("bac", "باك", "بكالوريا"))
                else None
            )
        if not diploma_specialty:
            diploma_specialty = profile.current_specialty or facts.get("diploma_specialty")
        if general_avg is None and profile.declared_overall_avg is not None:
            general_avg = float(profile.declared_overall_avg)
        if not interests:
            interests = extract_interests_from_profile_facts(facts)

    merged_subjects = list(payload.subjects)
    if not merged_subjects and db_grades:
        for gr in db_grades:
            merged_subjects.append(
                SubjectGradeInput(
                    subject_name=gr.subject_name,
                    grade=float(gr.grade_value),
                    grade_scale=float(gr.grade_scale) if gr.grade_scale else 20.0,
                    coefficient=float(gr.coefficient) if gr.coefficient is not None else None,
                    entry_source=gr.entry_source,
                )
            )
    elif not merged_subjects and profile is not None:
        profile_grades = facts.get("subject_grades")
        if isinstance(profile_grades, list):
            for grade in profile_grades:
                if not isinstance(grade, dict):
                    continue
                try:
                    merged_subjects.append(
                        SubjectGradeInput.model_validate(
                            {**grade, "entry_source": "DECLARED_CHAT"}
                        )
                    )
                except ValidationError:
                    continue

    return diploma_level, bac_section, diploma_specialty, general_avg, merged_subjects, interests


async def evaluate_eligibility_and_compatibility(
    db: AsyncSession,
    payload: EligibilityEvaluationRequest,
) -> EligibilityEvaluationResponse:
    """Run 1.3_Gatekeeper + 1.5_Advisor across active official PostgreSQL catalog programs."""
    if payload.candidate_id is not None:
        (
            diploma_level,
            raw_bac_section,
            diploma_specialty,
            raw_avg,
            subjects,
            interests,
        ) = await _hydrate_from_candidate_db(db, payload.candidate_id, payload)
    else:
        diploma_level = payload.current_diploma_level
        raw_bac_section = payload.bac_section
        diploma_specialty = payload.diploma_specialty
        raw_avg = payload.general_average
        subjects = list(payload.subjects)
        interests = list(payload.interests)

    norm_bac = normalize_bac_section(raw_bac_section)
    entry_track = infer_entry_track(
        explicit_entry_track=payload.entry_track,
        current_diploma_level=diploma_level,
        bac_section=norm_bac,
        diploma_specialty=diploma_specialty,
    )
    effective_avg = _compute_effective_average(raw_avg, subjects)

    missing_fields: list[str] = []
    if effective_avg is None:
        missing_fields.append("general_average")
    if entry_track == "bac" and norm_bac is None:
        missing_fields.append("bac_section")
    if entry_track in ("passerelle", "licence") and not diploma_specialty:
        missing_fields.append("diploma_specialty")

    # Fetch active official programs from PostgreSQL core.program
    prog_stmt = select(Program).where(Program.is_active.is_(True))
    if payload.school_scope and payload.school_scope != "all":
        prog_stmt = prog_stmt.where(Program.school_code == payload.school_scope)
    if payload.target_program_codes:
        prog_stmt = prog_stmt.where(Program.code.in_(payload.target_program_codes))
    prog_stmt = prog_stmt.order_by(Program.school_code.asc(), Program.code.asc())

    programs = list((await db.execute(prog_stmt)).scalars().all())
    if not programs:
        return EligibilityEvaluationResponse(
            overall_status="INELIGIBLE",
            normalized_entry_track=entry_track,
            normalized_bac_section=norm_bac,
            evaluated_average=effective_avg,
            total_programs_evaluated=0,
            missing_profile_fields=missing_fields,
        )

    program_ids = [p.id for p in programs]
    prereq_rows = list(
        (
            await db.execute(
                select(ProgramPrerequisite).where(
                    ProgramPrerequisite.program_id.in_(program_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    prereqs_by_pid: dict[uuid.UUID, list[ProgramPrerequisite]] = {}
    for pr in prereq_rows:
        prereqs_by_pid.setdefault(pr.program_id, []).append(pr)

    gatekeeper_results: list[ProgramGatekeeperResult] = []
    candidate_recs: list[ProgramCompatibilityRecommendation] = []

    for prog in programs:
        gk = evaluate_program_eligibility(
            prog,
            prereqs_by_pid.get(prog.id, []),
            entry_track=entry_track,
            bac_section=norm_bac,
            diploma_specialty=diploma_specialty,
            candidate_average=effective_avg,
            current_diploma_level=diploma_level,
        )
        gatekeeper_results.append(gk)

        if gk.verdict != "INELIGIBLE":
            rec = score_compatibilite(
                prog,
                gk,
                general_average=effective_avg,
                subjects=subjects,
                interests=interests,
            )
            candidate_recs.append(rec)

    # Deterministic ranking: ELIGIBLE before CONDITIONAL_REVIEW, highest score, code tie-breaker
    candidate_recs.sort(
        key=lambda r: (
            -_VERDICT_PRIORITY[r.eligibility_verdict],
            -r.compatibility_score,
            r.program_code,
        )
    )

    top_recs: list[ProgramCompatibilityRecommendation] = []
    for idx, rec in enumerate(candidate_recs[: payload.top_n], start=1):
        top_recs.append(rec.model_copy(update={"rank": idx}))

    eligible_count = sum(1 for g in gatekeeper_results if g.verdict == "ELIGIBLE")
    conditional_count = sum(1 for g in gatekeeper_results if g.verdict == "CONDITIONAL_REVIEW")
    ineligible_count = sum(1 for g in gatekeeper_results if g.verdict == "INELIGIBLE")

    if eligible_count > 0:
        overall: EligibilityVerdict = "ELIGIBLE"
    elif conditional_count > 0:
        overall = "CONDITIONAL_REVIEW"
    else:
        overall = "INELIGIBLE"

    return EligibilityEvaluationResponse(
        overall_status=overall,
        normalized_entry_track=entry_track,
        normalized_bac_section=norm_bac,
        evaluated_average=effective_avg,
        total_programs_evaluated=len(gatekeeper_results),
        eligible_count=eligible_count,
        conditional_review_count=conditional_count,
        ineligible_count=ineligible_count,
        recommendations=top_recs,
        gatekeeper_results=gatekeeper_results,
        missing_profile_fields=missing_fields,
    )
