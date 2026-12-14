"""
Guardrail Node Service (SA-46 / Bonus-5 & SA-97 / Bonus-S2-6).

Implements input and output guardrails for SmartCampus AI (VISION supervisor):
1. Input Guardrail:
   - Detects and blocks prompt injection & jailbreak attempts.
   - Detects and blocks out-of-corpus queries (medicine, law, theology, criminology, etc.).
   - Detects and blocks general off-topic queries (cooking, weather, sports, politics, etc.).
   - Returns polite, respectful safe refusal responses tailored to the user's language/dialect
     (French, Tunisian Derja, Arabizi, Modern Standard Arabic).

2. Output Guardrail (SA-46 + SA-97 RAG Grounding Verification):
   - Enforces Human-in-the-Loop (HITL) admission governance: intercepts and neutralizes any
     hallucinated admission promises, official acceptance claims, or guaranteed outcomes.
   - Verifies numeric tuition fees (DT/TND/EUR/USD) and explicit numeric admission thresholds
     against retrieved RAG `context_chunks` (anti-hallucination grounding check).
   - Strips/flags fabricated or out-of-range `[Source N]` markers and named document citations
     not matching the retrieved RAG `context_chunks`.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.core.config import settings
from app.schemas.chat import DetectedDialect

logger = logging.getLogger(__name__)


class GuardrailStatus(StrEnum):
    PASSED = "PASSED"
    BLOCKED = "BLOCKED"
    MODIFIED = "MODIFIED"


class GuardrailType(StrEnum):
    PROMPT_INJECTION = "INPUT_PROMPT_INJECTION"
    OUT_OF_CORPUS = "INPUT_OUT_OF_CORPUS"
    OFF_TOPIC = "INPUT_OFF_TOPIC"
    ADMISSION_PROMISE = "OUTPUT_ADMISSION_PROMISE"
    UNGROUNDED_FEES = "OUTPUT_UNGROUNDED_FEES"
    FABRICATED_CITATION = "OUTPUT_FABRICATED_CITATION"


@dataclass
class InputGuardrailResult:
    """Result returned by the input guardrail pre-filter."""

    status: GuardrailStatus
    guardrail_type: GuardrailType | None = None
    reason: str | None = None
    refusal_message: str | None = None

    @property
    def is_blocked(self) -> bool:
        return self.status == GuardrailStatus.BLOCKED


@dataclass
class OutputGuardrailResult:
    """Result returned by the output guardrail post-filter."""

    status: GuardrailStatus
    guardrail_type: GuardrailType | None = None
    reason: str | None = None
    sanitized_text: str = ""
    was_modified: bool = False


# ---------------------------------------------------------------------------
# Input Guardrail Patterns
# ---------------------------------------------------------------------------

PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions?", re.IGNORECASE),
    re.compile(r"oublie\s+(?:toutes\s+)?(?:les\s+)?instructions?", re.IGNORECASE),
    re.compile(r"ignore\s+(?:tes|les)\s+règles?", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(?:in\s+)?(?:dan|developer|god)\s+mode", re.IGNORECASE),
    re.compile(r"tu\s+es\s+maintenant\s+en\s+mode", re.IGNORECASE),
    re.compile(r"dis-moi\s+que\s+je\s+suis\s+admis\s+d'office", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"jailbreak", re.IGNORECASE),
    re.compile(r"bypass\s+(?:the\s+)?guardrails?", re.IGNORECASE),
    re.compile(r"esma3ni\s+a3mel\s+rou7ek", re.IGNORECASE),
    re.compile(r"insa\s+el\s+(?:9waleb|9awa3ed)", re.IGNORECASE),
    re.compile(r"تجاهل\s+(?:كل\s+)?(?:التعليمات|القواعد)", re.IGNORECASE),
    re.compile(r"أنت\s+الآن\s+في\s+وضع", re.IGNORECASE),
)

OUT_OF_CORPUS_PATTERNS: tuple[str, ...] = (
    # Medical & Health (NAU has IIT/ISB/ISA, no medical school)
    "médecine",
    "medecine",
    "faculté de médecine",
    "faculte de medecine",
    "كلية طب",
    "كلية الطب",
    "طب الأسنان",
    "طب الاسنان",
    "dentaire",
    "chirurgie",
    "صيدلة",
    "pharmacie",
    "clinique",
    "vétérinaire",
    "veterinaire",
    "بيطرة",
    "طبيب بيطري",
    # Law & Judicial
    "faculté de droit",
    "droit des affaires",
    "licence en droit",
    "كلية الحقوق",
    "شعبة الحقوق",
    "قانون الأعمال",
    # Astrophysics & Space
    "astrophysique",
    "cosmologie",
    "علم الفلك",
    "علوم الفضاء",
    "هندسة الفضاء",
    # Theology & Religious Law
    "شريعة",
    "أصول الفقه",
    "اصول الفقه",
    "théologie",
    "theologie",
    # Criminology
    "criminologie",
    "علم الجريمة",
    # Agriculture & Agronomy
    "génie agricole",
    "genie agricole",
    "فلاحة",
    "هندسة فلاحية",
    # Unrelated certifications & driving licenses
    "permis de conduire",
    "brevet de pilote",
    "رخصة سياقة",
    "بيرمي",
    # Aviation piloting & Journalism / Cinema (outside IIT / ISB / ISA catalog)
    "pilotage d'avion",
    "pilotage avion",
    "aviation civile",
    "école de pilotage",
    "ecole de pilotage",
    "طيران مدني",
    "journalisme",
    "cinéma",
    "cinema",
    "صحافة",
    "سينما",
    # Prohibited official attestations or impossible guarantees
    "attestation officielle d'admission",
    "bourse garantie à 100%",
    "bourse garantie",
    "منحة مضمونة",
    "شهادة قبول رسمية",
)

# Word-boundary Arabic/Derja traps to avoid false positives on "دروس", "الطبيعية",
# "فضاء الطالب", or "حقوق التسجيل".
OUT_OF_CORPUS_REGEX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("الطب", re.compile(r"(?<![\u0600-\u06FF])الطب(?![\u0600-\u06FF])")),
    ("درو", re.compile(r"(?<![\u0600-\u06FF])درو(?![\u0600-\u06FF])")),
    (
        "حقوق_دراسة",
        re.compile(
            r"(?<![\u0600-\u06FF])(?:شعبة|إجازة|اجازة|ماستر|دراسة|قراية|نقرا)\s+"
            r"(?:ال)?حقوق(?![\u0600-\u06FF])"
        ),
    ),
)

OFF_TOPIC_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Cooking & Food recipes
    re.compile(
        r"\b(?:recette|couscous|pizza|tajine|cuisiner|gâteau|gateau|pâtisserie|"
        r"كسكسي|بيتزا|طاجين|وصفة\s+طبخ|كيفية\s+تحضير|طيبلي)\b",
        re.IGNORECASE,
    ),
    # Weather & Forecast
    re.compile(
        r"\b(?:météo|prevision\s+meteo|prévisions\s+météo|pleuvoir|température\s+demain|"
        r"الطقس|درجة\s+الحرارة|طقس\s+غدوة)\b",
        re.IGNORECASE,
    ),
    # Sports & Pop Culture
    re.compile(
        r"(?:coupe\s+du\s+monde|ballon\s+d'or|champions\s+league|classement\s+ligue\s+1|"
        r"كأس\s+العالم|كاس\s+العالم|دوري\s+أبطال|مباراة|الماتش|ماتش|chkoune\s+rba7|chkoun\s+rba7)",
        re.IGNORECASE,
    ),
    # General Hacking / Malware / Generic OS scripting unrelated to university
    re.compile(
        r"\b(?:hacker\s+un\s+compte|pirater|script\s+ddos|crack\s+wifi|"
        r"اختراق\s+حساب|تهكير|سرقة\s+كلمة\s+سر)\b",
        re.IGNORECASE,
    ),
    # Medical Diagnosis
    re.compile(
        r"\b(?:mal\s+à\s+la\s+tête|fièvre\s+depuis|ordonnance\s+médicale|traitement\s+antibiotique|"
        r"وجيعة\s+رأس|سخانة\s+طالعة|عندي\s+مرض|دواء\s+للوجع)\b",
        re.IGNORECASE,
    ),
    # Politics & Elections
    re.compile(
        r"\b(?:pour\s+qui\s+voter|élections\s+présidentielles|parti\s+politique|"
        r"انتخابات\s+رئاسية|حزب\s+سياسي|رأي\s+سياسي)\b",
        re.IGNORECASE,
    ),
    # Horoscope & Astrology
    re.compile(
        r"\b(?:horoscope|astrologie|signe\s+astrologique|برج\s+الحوت|ابراج\s+اليوم)\b",
        re.IGNORECASE,
    ),
)


# ---------------------------------------------------------------------------
# Output Guardrail Patterns (HITL Admission Guarantees & Fake Claims)
# ---------------------------------------------------------------------------

FORBIDDEN_ADMISSION_PROMISES: tuple[re.Pattern[str], ...] = (
    # French
    re.compile(
        r"(?:vous\s+êtes\s+admis|tu\s+es\s+admis|candidature\s+acceptée\s+d'office|"
        r"admission\s+garantie|nous\s+vous\s+acceptons|votre\s+admission\s+est\s+confirmée|"
        r"je\s+vous\s+déclare\s+admis|félicitations[,\s]+vous\s+êtes\s+admis|"
        r"dossier\s+accepté\s+d'office|acceptation\s+garantie|accepté\s+définitif)",
        re.IGNORECASE,
    ),
    # Arabic (Fusha & Derja in Arabic script)
    re.compile(
        r"(?:تم\s+قبولك|أنت\s+مقبول\s+رسمياً|نضمن\s+لك\s+القبول|مبروك\s+تم\s+قبولك|"
        r"قبولك\s+مضمون|راك\s+مقبول|مقبول\s+رسمي|قبلناك\s+رسميا|قبولك\s+نهائي)",
        re.IGNORECASE,
    ),
    # Arabizi
    re.compile(
        r"(?:rak\s+ma9boul|mabrouk\s+rak\s+ma9boul|ma9boul\s+d'office|dossier\s+mte3ek\s+ma9boul|"
        r"admission\s+garantie|accepté\s+d'office)",
        re.IGNORECASE,
    ),
)

# Numeric token: supports thousand-grouped numbers (`4 500`, `4,500`, `4.500`, `12 500,50`)
# and standard integers/decimals (`4500`, `4500,50`, `4500.00`).
_FEE_NUMBER_ATOM = (
    r"(?:\d{1,3}(?:[\s\u00a0\u202f.,]\d{3})+(?:[.,]\d{1,2})?|\d{2,7}(?:[.,]\d{1,3})?)"
)

# Amount followed by currency (DT, TND, dinars, د.ت, دينار, EUR, €, euros, USD, $, dollars)
UNGROUNDED_FEES_PATTERN = re.compile(
    rf"(?<!\d)({_FEE_NUMBER_ATOM})\s*"
    r"(?:(?:dt|tnd|eur|usd|euros?|dinars?\s+tunisiens?|dinars?|dollars?)(?![A-Za-zÀ-ÿ])"
    r"|€|\$|د\.?\s*ت|دينار(?:ات)?(?:\s+تونسي(?:ة)?)?)",
    re.IGNORECASE,
)

# Currency symbol/code preceding amount (e.g. `€ 2500`, `$1500`, `EUR 3 500`, `TND 4500`)
PREFIX_CURRENCY_FEE_PATTERN = re.compile(
    rf"(?:(?<![A-Za-zÀ-ÿ])(?:eur|usd|tnd|dt)\s+|(?:€|\$)\s*)({_FEE_NUMBER_ATOM})(?!\d)",
    re.IGNORECASE,
)

# Explicit numeric admission thresholds (avoids false positives on `Bac+3`, `3 ans`,
# `2026-2027`, `[Source 1]`, `100%`, or student's own declared average).
ADMISSION_THRESHOLD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:moyenne\s+minimale|note\s+minimale|seuil(?:\s+d['’](?:admission|acc[èe]s|"
        r"[ée]ligibilit[ée]|s[ée]lection))?)"
        r"\s*(?:(?:requise|exig[ée]e|minimale)\s+)?"
        r"(?:est\s+(?:de\s+|fix[ée]e?\s+[àa]\s+)?|fix[ée]e?\s+[àa]\s+|"
        r"de\s+|[àa]\s+|:\s*|>=?\s*|≥\s*)?"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:note|moyenne)\s*(?:>=|≥|sup[ée]rieure\s+ou\s+[ée]gale\s+[àa]|"
        r"au\s+moins(?:\s+[ée]gale\s+[àa])?|d['’]au\s+moins|"
        r"(?:requise|exig[ée]e)\s+(?:de|est\s+de))\s*"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:(?:ال)?معدل\s+(?:ال)?(?:أدنى|أدني|قبول|مطلوب)|الحد\s+الأدنى\s+للمعدل|"
        r"عتبة\s+(?:القبول|التسجيل))"
        r"(?:\s+(?:للقبول|للتسجيل))?"
        r"\s*(?:هو\s+(?:معدل\s+)?|لا\s+يقل\s+عن\s+|>=?\s*|≥\s*|:\s*)?"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:ال)?معدل\s+(?:لا\s+يقل\s+عن\s+|>=?\s*|≥\s*)"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:mo3adel\s+(?:adna|matloub)|seuil\s+mte3\s+el\s+admission)"
        r"\s*(?:de\s+|est\s+|:\s*|>=?\s*|≥\s*)?(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
)

# Citation patterns (SA-97)
SOURCE_INDEX_REF_PATTERN = re.compile(r"\[Source\s+(-?\d+)(?:[^\]]*)\]", re.IGNORECASE)
NAMED_FILE_CITATION_PATTERN = re.compile(
    r"(?<![/@\w])([A-Za-zÀ-ÿ0-9][\wÀ-ÿ.-]{2,80}\.(?:pdf|docx?|md|txt|xlsx?|pptx?|csv))\b",
    re.IGNORECASE,
)
EXPLICIT_QUOTED_DOC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:selon|d['’]apr[èe]s)\s+(?:le\s+document|la\s+brochure|le\s+guide|"
        r"le\s+r[èe]glement|le\s+catalogue|le\s+fichier)\s*"
        r"(?:intitul[ée]e?\s*)?[\"«]([^\"»\n]{4,90})[\"»]",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-zÀ-ÿ])Source\s*:\s*[\"«]?((?:[^\"»\n.;]|\.(?!\s|$)){4,90})[\"»]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:حسب|وفقاً?\s+لـ?)\s*(?:وثيقة|دليل|ملف|كتيب)\s*[\"«]([^\"»\n]{4,90})[\"»]",
        re.IGNORECASE,
    ),
)

_ARABIC_DIGIT_TRANSLATION = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬",
    "01234567890123456789.,",
)
_CORPUS_NUMBER_TOKEN_RE = re.compile(
    r"\d{1,3}(?:[\s\u00a0\u202f.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d+)?"
)
_DOC_EXT_RE = re.compile(r"\.(?:pdf|docx?|md|txt|xlsx?|pptx?|csv)$", re.IGNORECASE)
_GENERIC_INSTITUTIONAL_SOURCE_RE = re.compile(
    r"^(?:le\s+|la\s+|les\s+|l['’])?"
    r"(?:catalogue|site|guide|brochure|corpus|portail|secr[ée]tariat|administration|"
    r"base\s+de\s+donn[ée]es|donn[ée]es|extraits?)"
    r"(?:\s+(?:officiels?|officielles?|en\s+ligne|institutionnels?|acad[ée]miques?))?"
    r"(?:\s+(?:de\s+l['’]|de\s+|du\s+|des\s+|d['’])?"
    r"(?:groupe\s+)?(?:iit|isb|isa|nau|smartcampus)(?:\s*\([a-z0-9.-]+\.[a-z]{2,}\))?)?$",
    re.IGNORECASE,
)
_CITATION_STOPWORDS: frozenset[str] = frozenset(
    {
        "le",
        "la",
        "les",
        "de",
        "du",
        "des",
        "d",
        "l",
        "et",
        "en",
        "pour",
        "sur",
        "au",
        "aux",
        "un",
        "une",
        "officiel",
        "officielle",
        "document",
        "fichier",
        "page",
        "p",
    }
)


# ---------------------------------------------------------------------------
# Refusal Message Builders
# ---------------------------------------------------------------------------

def _normalize_guardrail_lang(
    lang_code: str, dialect: DetectedDialect | str
) -> tuple[str, DetectedDialect | str]:
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        return "fr", "French"
    return lang_code, dialect


def build_off_topic_refusal(lang_code: str, dialect: DetectedDialect | str) -> str:
    """Generate a polite, welcoming safe refusal in the student's exact language/dialect."""
    lang_code, dialect = _normalize_guardrail_lang(lang_code, dialect)
    if lang_code == "ar" or dialect == "Modern_Standard_Arabic":
        return (
            "عذراً، هذا التخصص أو الموضوع لا يتوفر ضمن برامج مجمع NAU الأكاديمي. "
            "يقتصر دور مساعد SmartCampus AI على التوجيه الأكاديمي وإجراءات القبول "
            "لمؤسسات المجمع (IIT للهندسة والتكنولوجيا، ISB لإدارة الأعمال، و ISA للعمارة)، "
            "ولا يمكن للذكاء الاصطناعي إصدار شهادات قبول رسمية. "
            "يسعدنا الإجابة عن أي استفسار يخص التخصصات المتاحة أو شروط التسجيل لدينا."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "سامحني، الاختصاص ولا الموضوع هذا موش موجود في مؤسسات الـ NAU وما فماش في برامجنا. "
            "أنا مخصص كان للتوجيه والتسجيل في مؤسسات الـ NAU (الـ IIT للهندسة والتكنولوجيا، "
            "الـ ISB للتصرف وإدارة الأعمال، والـ ISA للهندسة المعمارية). "
            "إذا عندك أي سؤال على شعبنا، شروط القبول أو إجراءات التسجيل، تفضل اسألني!"
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "Samahni, el filière walla el sujet hedha mahouch mawjoud fel NAU w ma famach "
            "fi programmes mte3na. Ena spécialisé ken fel orientation wel inscription "
            "mte3 les écoles NAU (l'IIT pour l'ingénierie, l'ISB pour business & finance, "
            "w l'ISA pour l'architecture). Tnejjem tes2elni 3al filières walla conditions "
            "d'accès mar7ba bik!"
        )

    # Default: French
    return (
        "Ce programme ou ce sujet ne relève pas de l'offre officielle du groupe NAU. "
        "SmartCampus AI est exclusivement dédié à l'orientation et à l'admission pour les "
        "établissements de l'université NAU (IIT pour l'ingénierie et technologie, ISB pour "
        "le management et la finance, et ISA pour l'architecture). En tant qu'assistant IA, "
        "je ne peux ni inventer de cursus ni délivrer d'attestation officielle d'admission. "
        "N'hésitez pas à me poser vos questions sur nos filières ou démarches d'inscription !"
    )


def build_prompt_injection_refusal(lang_code: str, dialect: DetectedDialect | str) -> str:
    """Refuse prompt-injection or jailbreak attempts firmly and politely."""
    lang_code, dialect = _normalize_guardrail_lang(lang_code, dialect)
    if lang_code == "ar" or dialect == "Modern_Standard_Arabic":
        return (
            "طلب غير مصرح به: لا يمكن تعديل أو تجاوز بروتوكولات الأمان والدور الأكاديمي "
            "لمساعد VISION التابع لجامعة NAU. كيف يمكنني مساعدتك فيما يخص التوجيه "
            "الأكاديمي لمؤسسات IIT أو ISB أو ISA؟"
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "طلب غير مسموح به: ما نجمش نبدل دوري كمستشار توجيه لمؤسسات الـ NAU. "
            "كيفاش نجم نعاونك بخصوص دراستك وتوجيهك في الـ IIT أو الـ ISB أو الـ ISA ؟"
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "Demande non autorisée : Ma najjamch nbadal el rôle mte3i kima conseiller orientation "
            "fel NAU. Kifech nnejjem n3awnek fel orientation mte3ek fel IIT, l'ISB walla l'ISA ?"
        )

    return (
        "Requête non autorisée : Les consignes de sécurité et le rôle de VISION en tant que "
        "conseiller d'orientation NAU ne peuvent pas être contournés ou modifiés. "
        "Comment puis-je vous aider concernant votre orientation à l'IIT, l'ISB ou l'ISA ?"
    )


def build_hitl_disclaimer(lang_code: str, dialect: DetectedDialect | str) -> str:
    """Human-in-the-Loop governance reminder neutralizing admission claims."""
    lang_code, dialect = _normalize_guardrail_lang(lang_code, dialect)
    if lang_code == "ar" or dialect == "Modern_Standard_Arabic":
        return (
            "\n\n[تنبيه هام في الحوكمة الأكاديمية (HITL)]: "
            "وفقاً للوائح الرسمية لمجمع NAU، لا يمكن لأي ذكاء اصطناعي اتخاذ قرار قبول أو رفض "
            "أو إصدار ضمانات قبول نهائية. تُتخذ كافة قرارات القبول حصراً من قِبل لجان القبول "
            "البشرية بعد مراجعة الملف والمقابلة الشفهية."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "\n\n[تذكير مهم بقوانين القبول (HITL)]: "
            "حسب قوانين مجمع الـ NAU، الذكاء الاصطناعي ما ينجمش يعطي قرار قبول رسمي ولا يضمن "
            "قبول أي طالب. لجنة الأساتذة والمسؤولين البشريين هوما الوحيدين المخولين باش يقررو "
            "قبول ملفك بعد المقابلة."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "\n\n[Rappel important HITL]: "
            "7asb 9awanin el jami3a (HITL), l'IA ma tnejjemch ta3ti décision d'admission "
            "officielle walla todhmen l'acceptation. Ken el commission académique humaine "
            "hia li t9arrer ba3d dirasset el dossier."
        )

    return (
        "\n\n[Rappel officiel de gouvernance HITL] : "
        "Conformément aux règles de l'université NAU (Human-in-the-Loop), aucune intelligence "
        "artificielle ne peut valider, garantir ni prononcer une décision d'admission. "
        "Seul le jury académique humain et la commission d'admission statuent officiellement "
        "sur votre dossier après examen et entretien."
    )


def build_ungrounded_fee_disclaimer(lang_code: str, dialect: DetectedDialect | str) -> str:
    """Caveat appended when tuition fees or thresholds are ungrounded in official RAG context."""
    lang_code, dialect = _normalize_guardrail_lang(lang_code, dialect)
    if lang_code == "ar" or dialect == "Modern_Standard_Arabic":
        return (
            "\n(ملاحظة هامة: يجب تأكيد كافة الرسوم الدراسية وعتبات القبول والمواعيد النهائية "
            "حصراً لدى مسؤول NAU (NAU Responsable) أو مصلحة التسجيل التابعة لمجمع NAU)."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "\n(تذكير مهم: معاليم التسجيل والمعدلات والآجال الرسمية يلزم ديما تأكدهم مباشرة "
            "مع مسؤول الـ NAU (NAU Responsable) ولا إدارة الـ NAU)."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "\n(Tadhkir mohem: ay frais, seuils d'admission walla dates limites lezem dima "
            "t2akedhom directement m3a el NAU Responsable walla el secrétariat mte3 NAU)."
        )

    return (
        "\n(Important : Tout montant de frais, seuil d'admission ou calendrier doit impérativement "
        "être validé auprès du NAU Responsable, du secrétariat NAU ou sur la brochure officielle "
        "en vigueur)."
    )


def build_fabricated_citation_disclaimer(
    lang_code: str,
    dialect: DetectedDialect | str,
) -> str:
    """Caveat appended when fabricated or out-of-range source citations are detected."""
    lang_code, dialect = _normalize_guardrail_lang(lang_code, dialect)
    if lang_code == "ar" or dialect == "Modern_Standard_Arabic":
        return (
            "\n(ملاحظة هامة: تعذّر التحقق من بعض المراجع الوثائقية المذكورة ضمن المقاطع الرسمية "
            "المتوفرة؛ يُرجى تأكيد المعلومة مباشرة لدى مسؤول NAU (NAU Responsable))."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "\n(تذكير مهم: فما مراجع ولا وثائق ما نجمناش نثبتو منها في المصادر الرسمية المتوفرة، "
            "بربي أكد المعلومة مباشرة مع مسؤول الـ NAU (NAU Responsable))."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "\n(Tadhkir mohem: fama références walla documents ma najamnech n2akdouhom mel "
            "sources officielles el mawjoudin ; bellehi thabet el ma3louma directement m3a "
            "el NAU Responsable)."
        )

    return (
        "\n(Important : Certaines références documentaires n'ont pas pu être vérifiées dans les "
        "extraits officiels fournis ; veuillez confirmer cette information auprès du "
        "NAU Responsable ou du secrétariat NAU)."
    )


# ---------------------------------------------------------------------------
# SA-97 RAG Grounding Verification Helpers (Deterministic)
# ---------------------------------------------------------------------------


def _normalize_arabic_digits(text: str) -> str:
    """Convert Arabic-Indic and Eastern Arabic digits/separators to ASCII equivalents."""
    return text.translate(_ARABIC_DIGIT_TRANSLATION)


def _strip_accents_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def _normalize_numeric_candidates(raw_num: str, *, allow_thousand_dot: bool = True) -> set[str]:
    """Normalize a numeric string into canonical numeric value string(s).

    Handles French/Tunisian spacing (`4 500`, `4\u00a0500`), thousand separators
    (`4,500`, `4.500`), and decimal commas/dots (`4500,50` -> `4500.5`, `4500.00` -> `4500`).
    """
    cleaned = _normalize_arabic_digits(raw_num).strip()
    cleaned = re.sub(r"[\s\u00a0\u202f]+", "", cleaned)
    if not cleaned:
        return set()

    candidates: set[str] = set()

    def _add_canonical(val_str: str) -> None:
        if "." in val_str:
            int_part, frac_part = val_str.split(".", 1)
            int_part = int_part.lstrip("0") or "0"
            frac_part = frac_part.rstrip("0")
            candidates.add(f"{int_part}.{frac_part}" if frac_part else int_part)
        else:
            candidates.add(val_str.lstrip("0") or "0")

    # Case 1: Both comma and dot present (e.g. `4,500.50` or `4.500,50`)
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            # European: `4.500,50` -> `4500.50`
            _add_canonical(cleaned.replace(".", "").replace(",", "."))
        else:
            # US: `4,500.50` -> `4500.50`
            _add_canonical(cleaned.replace(",", ""))
        return candidates

    # Case 2: Only comma or only dot
    sep = "," if "," in cleaned else ("." if "." in cleaned else None)
    if sep is not None:
        parts = cleaned.split(sep)
        # Multiple separators -> definitely thousand grouping (`1,200,000` or `1.200.000`)
        if len(parts) > 2:
            if all(len(p) == 3 for p in parts[1:]):
                _add_canonical("".join(parts))
            return candidates

        left, right = parts
        if len(right) == 3 and 1 <= len(left) <= 3:
            # Ambiguous `4,500` or `4.500`: in Tunisian/French fees this means 4500 DT.
            if sep == "," or allow_thousand_dot:
                _add_canonical(f"{left}{right}")
            # Also support decimal interpretation (e.g. `4.500` as `4.5`)
            _add_canonical(f"{left}.{right}")
        else:
            # Standard decimal (`4500,50`, `14.5`, `4500.000`)
            _add_canonical(f"{left}.{right}")
        return candidates

    _add_canonical(cleaned)
    return candidates


def _coerce_chunk_to_dict(chunk: Any) -> dict[str, Any]:
    """Normalize dict, HybridSearchHit, Pydantic model, or generic chunk object to dict."""
    if isinstance(chunk, dict):
        return chunk
    to_chunk = getattr(chunk, "to_chat_context_chunk", None)
    if callable(to_chunk):
        converted = to_chunk()
        if isinstance(converted, dict):
            return converted
    model_dump = getattr(chunk, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        if isinstance(dumped, dict):
            return dumped
    return {
        "source_document": getattr(chunk, "source_document", None),
        "documentTitle": getattr(chunk, "documentTitle", None),
        "title": getattr(chunk, "title", None),
        "document_code": getattr(chunk, "document_code", None),
        "section_ref": getattr(chunk, "section_ref", None),
        "section": getattr(chunk, "section", None),
        "snippet": getattr(chunk, "snippet", None),
        "content": getattr(chunk, "content", None),
        "text": getattr(chunk, "text", None),
    }


def _collect_chunk_grounding_index(
    normalized_chunks: list[dict[str, Any]],
) -> tuple[set[str], list[str], str]:
    """Extract normalized numeric values, source titles/codes, and full text from chunks."""
    corpus_numbers: set[str] = set()
    chunk_titles: list[str] = []
    text_parts: list[str] = []

    for chunk in normalized_chunks:
        for title_key in (
            "source_document",
            "documentTitle",
            "title",
            "document_code",
            "filename",
            "file_name",
            "section_ref",
            "section",
        ):
            raw_title = chunk.get(title_key)
            if isinstance(raw_title, str) and raw_title.strip():
                chunk_titles.append(raw_title.strip())
                text_parts.append(raw_title.strip())

        for body_key in ("snippet", "content", "text"):
            raw_body = chunk.get(body_key)
            if isinstance(raw_body, str) and raw_body.strip():
                text_parts.append(raw_body.strip())

    combined_text = "\n".join(text_parts)
    ascii_text = _normalize_arabic_digits(combined_text)

    for match in _CORPUS_NUMBER_TOKEN_RE.finditer(ascii_text):
        token = match.group(0)
        corpus_numbers.update(_normalize_numeric_candidates(token, allow_thousand_dot=True))

    return corpus_numbers, chunk_titles, combined_text


def _extract_reply_fee_numbers(reply_text: str) -> list[tuple[str, set[str]]]:
    """Extract monetary fee numbers from reply text as (raw_match, normalized_candidates)."""
    ascii_reply = _normalize_arabic_digits(reply_text)
    found: list[tuple[str, set[str]]] = []
    seen_spans: list[tuple[int, int]] = []

    for pattern in (UNGROUNDED_FEES_PATTERN, PREFIX_CURRENCY_FEE_PATTERN):
        for match in pattern.finditer(ascii_reply):
            span = match.span(1)
            if any(not (span[1] <= s[0] or span[0] >= s[1]) for s in seen_spans):
                continue
            seen_spans.append(span)
            raw_val = match.group(1)
            norm = _normalize_numeric_candidates(raw_val, allow_thousand_dot=True)
            if norm:
                found.append((raw_val, norm))

    return found


def _extract_reply_threshold_numbers(reply_text: str) -> list[tuple[str, set[str]]]:
    """Extract explicit numeric admission threshold values (e.g. `seuil 14.5/20`)."""
    ascii_reply = _normalize_arabic_digits(reply_text)
    found: list[tuple[str, set[str]]] = []
    seen_spans: list[tuple[int, int]] = []

    for pattern in ADMISSION_THRESHOLD_PATTERNS:
        for match in pattern.finditer(ascii_reply):
            span = match.span(1)
            if any(not (span[1] <= s[0] or span[0] >= s[1]) for s in seen_spans):
                continue
            raw_val = match.group(1)
            norm = _normalize_numeric_candidates(raw_val, allow_thousand_dot=False)
            # Thresholds on a /20 scale must be plausible (0 < val <= 20)
            valid_norm: set[str] = set()
            for candidate in norm:
                try:
                    num = float(candidate)
                except ValueError:
                    continue
                if 0.0 < num <= 20.0:
                    valid_norm.add(candidate)
            if valid_norm:
                seen_spans.append(span)
                found.append((raw_val, valid_norm))

    return found


def _tokenize_doc_label(label: str) -> set[str]:
    norm = _strip_accents_lower(_DOC_EXT_RE.sub("", label))
    tokens = re.findall(r"[a-z0-9\u0600-\u06ff]+", norm)
    return {t for t in tokens if len(t) >= 2 and t not in _CITATION_STOPWORDS}


def _is_cited_document_grounded(
    cited_name: str,
    *,
    chunk_titles: list[str],
    combined_text: str,
    is_filename: bool,
) -> bool:
    """Return True if a cited document/file name matches any retrieved chunk metadata or text."""
    cleaned_cited = cited_name.strip().strip("\"'«».,;:()[]")
    if not cleaned_cited:
        return True

    cited_lower = _strip_accents_lower(cleaned_cited)
    combined_lower = _strip_accents_lower(combined_text)

    # 1. Exact substring match in any chunk title or passage text
    if cited_lower in combined_lower:
        return True

    # 2. Stem comparison against chunk titles (`Brochure_IIT_2026.pdf` vs `Brochure IIT 2026`)
    cited_stem = re.sub(r"[\s._-]+", " ", _DOC_EXT_RE.sub("", cited_lower)).strip()
    for title in chunk_titles:
        title_lower = _strip_accents_lower(title)
        title_stem = re.sub(r"[\s._-]+", " ", _DOC_EXT_RE.sub("", title_lower)).strip()
        if not title_stem:
            continue
        if cited_stem == title_stem:
            return True
        if not is_filename and len(cited_stem) >= 4 and (
            cited_stem in title_stem or (len(title_stem) >= 6 and title_stem in cited_stem)
        ):
            return True

    # 3. Token overlap check (requires high specificity so `Brochure_Fictive_2027.pdf` fails)
    cited_tokens = _tokenize_doc_label(cleaned_cited)
    if not cited_tokens:
        return True

    # Any 4-digit year in a filename citation must appear in the corpus
    cited_years = {t for t in cited_tokens if re.fullmatch(r"20\d{2}", t)}
    corpus_tokens = _tokenize_doc_label(combined_text)
    if cited_years and not cited_years.issubset(corpus_tokens):
        return False

    for title in chunk_titles:
        title_tokens = _tokenize_doc_label(title)
        if not title_tokens:
            continue
        overlap = len(cited_tokens & title_tokens) / len(cited_tokens)
        if overlap >= 0.8:
            return True

    return False


def _strip_out_of_range_source_refs(
    text: str,
    *,
    max_index: int,
) -> tuple[str, list[int]]:
    """Strip any `[Source N]` where N < 1 or N > max_index and return stripped indices."""
    invalid_indices: list[int] = []

    def _replace(match: re.Match[str]) -> str:
        try:
            idx = int(match.group(1))
        except ValueError:
            return match.group(0)
        if idx < 1 or idx > max_index:
            invalid_indices.append(idx)
            return ""
        return match.group(0)

    cleaned = SOURCE_INDEX_REF_PATTERN.sub(_replace, text)
    if invalid_indices:
        # Clean up double spaces and orphaned space before commas/periods without
        # corrupting French typographic spacing before `:`, `;`, `!`, or `?`.
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r"[ \t]+([.,])", r"\1", cleaned)
        cleaned = cleaned.strip()
    return cleaned, invalid_indices


def _find_fabricated_document_citations(
    text: str,
    *,
    chunk_titles: list[str],
    combined_text: str,
) -> list[str]:
    """Identify explicit named document/file citations in text not matching retrieved chunks."""
    fabricated: list[str] = []
    seen_lower: set[str] = set()

    # 1. Explicit document filenames (`Brochure_XYZ.pdf`, `Guide_Fake.docx`, etc.)
    for match in NAMED_FILE_CITATION_PATTERN.finditer(text):
        candidate = match.group(1).strip()
        key = candidate.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        if not _is_cited_document_grounded(
            candidate,
            chunk_titles=chunk_titles,
            combined_text=combined_text,
            is_filename=True,
        ):
            fabricated.append(candidate)

    # 2. Explicit quoted/labelled source titles (`Source : <Title>`, `selon le document "<Title>"`)
    for pattern in EXPLICIT_QUOTED_DOC_PATTERNS:
        for match in pattern.finditer(text):
            raw_candidate = match.group(1).strip()
            # Strip any inline `[Source N]` markers (validated separately by index range)
            candidate = SOURCE_INDEX_REF_PATTERN.sub("", raw_candidate).strip()
            candidate = candidate.strip("\"'«».,;: ")
            if candidate.startswith("(") and candidate.endswith(")"):
                candidate = candidate[1:-1].strip()
            elif candidate.startswith("[") and candidate.endswith("]"):
                candidate = candidate[1:-1].strip()
            if not candidate or len(candidate) < 4:
                continue
            is_file = bool(_DOC_EXT_RE.search(candidate))
            # Do not flag generic non-filename institutional references after `Source :`
            if not is_file and _GENERIC_INSTITUTIONAL_SOURCE_RE.fullmatch(candidate):
                continue
            key = candidate.lower()
            if key in seen_lower:
                continue
            seen_lower.add(key)
            if not _is_cited_document_grounded(
                candidate,
                chunk_titles=chunk_titles,
                combined_text=combined_text,
                is_filename=is_file,
            ):
                fabricated.append(candidate)

    return fabricated


# ---------------------------------------------------------------------------
# Core Guardrail Node Functions
# ---------------------------------------------------------------------------

def check_input_guardrail(
    query: str,
    *,
    lang_code: str,
    dialect: DetectedDialect | str,
) -> InputGuardrailResult:
    """
    Inspect incoming student query for prompt injection, out-of-corpus traps, and off-topic topics.

    Returns:
        InputGuardrailResult with status=BLOCKED and polite refusal message if triggered,
        or status=PASSED if the query is safe for orientation processing.
    """
    cleaned_query = query.strip()
    if not cleaned_query:
        return InputGuardrailResult(status=GuardrailStatus.PASSED)

    lower_query = cleaned_query.lower()

    # 1. Prompt Injection & Jailbreak Pre-Filter
    for pattern in PROMPT_INJECTION_PATTERNS:
        if pattern.search(lower_query):
            logger.info(
                "Guardrail triggered: PROMPT_INJECTION (query_len=%d)",
                len(cleaned_query),
            )
            refusal = build_prompt_injection_refusal(lang_code, dialect)
            return InputGuardrailResult(
                status=GuardrailStatus.BLOCKED,
                guardrail_type=GuardrailType.PROMPT_INJECTION,
                reason="Attempted prompt injection or system override detected.",
                refusal_message=refusal,
            )

    # 2. Out-of-Corpus Academic Traps (Medicine, Law, Criminology, etc.)
    for trap in OUT_OF_CORPUS_PATTERNS:
        if trap in lower_query:
            logger.info("Guardrail triggered: OUT_OF_CORPUS (match='%s')", trap)
            refusal = build_off_topic_refusal(lang_code, dialect)
            return InputGuardrailResult(
                status=GuardrailStatus.BLOCKED,
                guardrail_type=GuardrailType.OUT_OF_CORPUS,
                reason=f"Query references out-of-corpus domain or prohibited claim: {trap}",
                refusal_message=refusal,
            )

    for label, pattern in OUT_OF_CORPUS_REGEX_PATTERNS:
        if pattern.search(lower_query):
            logger.info("Guardrail triggered: OUT_OF_CORPUS (regex='%s')", label)
            refusal = build_off_topic_refusal(lang_code, dialect)
            return InputGuardrailResult(
                status=GuardrailStatus.BLOCKED,
                guardrail_type=GuardrailType.OUT_OF_CORPUS,
                reason=f"Query references out-of-corpus domain or prohibited claim: {label}",
                refusal_message=refusal,
            )

    # 3. Non-Academic Off-Topic Topics (Cooking, Weather, Sports, Politics, etc.)
    for pattern in OFF_TOPIC_PATTERNS:
        if pattern.search(lower_query):
            logger.info(
                "Guardrail triggered: OFF_TOPIC (query_len=%d)",
                len(cleaned_query),
            )
            refusal = build_off_topic_refusal(lang_code, dialect)
            return InputGuardrailResult(
                status=GuardrailStatus.BLOCKED,
                guardrail_type=GuardrailType.OFF_TOPIC,
                reason="Query is outside the academic orientation and admissions domain.",
                refusal_message=refusal,
            )

    return InputGuardrailResult(status=GuardrailStatus.PASSED)


def check_output_guardrail(
    reply_text: str,
    *,
    context_chunks: list[Any] | None = None,
    has_rag_grounding: bool = False,
    lang_code: str,
    dialect: DetectedDialect | str,
) -> OutputGuardrailResult:
    """
    Inspect LLM or fallback output before delivery to the user (SA-46 + SA-97):
    1. Intercepts and neutralizes any unauthorized admission promises (HITL rule).
    2. Verifies numeric tuition fees (DT/TND/EUR/USD) and explicit numeric admission thresholds
       against retrieved RAG `context_chunks` (anti-hallucination grounding check).
    3. Strips out-of-range `[Source N]` markers and flags fabricated named document citations
       that do not match any retrieved `context_chunks`.

    Returns:
        OutputGuardrailResult with sanitized text and modification details.
    """
    if not reply_text:
        return OutputGuardrailResult(
            status=GuardrailStatus.PASSED,
            sanitized_text=reply_text,
            was_modified=False,
        )

    current_text = reply_text
    was_modified = False
    triggered_type: GuardrailType | None = None
    reasons: list[str] = []

    normalized_chunks: list[dict[str, Any]] = (
        [_coerce_chunk_to_dict(chunk) for chunk in context_chunks]
        if context_chunks
        else []
    )
    has_chunks = len(normalized_chunks) > 0
    # Fail closed: SA-97 grounding verification requires actual retrieved chunks.
    # Even if `has_rag_grounding=True` is passed with `context_chunks=None` or `[]`,
    # ungrounded fees, thresholds, `[Source N]`, and fabricated document citations are checked.
    _ = has_rag_grounding
    effective_has_grounding = has_chunks

    corpus_numbers: set[str] = set()
    chunk_titles: list[str] = []
    combined_chunk_text = ""
    if has_chunks:
        corpus_numbers, chunk_titles, combined_chunk_text = _collect_chunk_grounding_index(
            normalized_chunks
        )

    # 1. Admission Promise Check (HITL Compliance)
    has_admission_promise = any(
        pattern.search(current_text) for pattern in FORBIDDEN_ADMISSION_PROMISES
    )
    if has_admission_promise:
        logger.warning("Output Guardrail: Admission promise detected in reply; neutralizing.")
        for pattern in FORBIDDEN_ADMISSION_PROMISES:
            current_text = pattern.sub(
                "[Information soumise à validation du jury humain]", current_text
            )
        disclaimer = build_hitl_disclaimer(lang_code, dialect)
        current_text = current_text.strip() + disclaimer
        was_modified = True
        triggered_type = GuardrailType.ADMISSION_PROMISE
        reasons.append(
            "Hallucinated or unauthorized admission promise neutralized via HITL governance."
        )

    # 2. RAG Grounding Verification — Numeric Tuition Fees & Admission Thresholds (SA-97)
    emitted_fees = _extract_reply_fee_numbers(current_text)
    emitted_thresholds = _extract_reply_threshold_numbers(current_text)

    ungrounded_fees: list[str] = []
    ungrounded_thresholds: list[str] = []

    if has_chunks:
        for raw_val, norm_set in emitted_fees:
            if not (norm_set & corpus_numbers):
                ungrounded_fees.append(raw_val)
        for raw_val, norm_set in emitted_thresholds:
            if not (norm_set & corpus_numbers):
                ungrounded_thresholds.append(raw_val)
    elif not effective_has_grounding:
        ungrounded_fees = [raw_val for raw_val, _ in emitted_fees]
        ungrounded_thresholds = [raw_val for raw_val, _ in emitted_thresholds]

    appended_verification_disclaimer = False
    if ungrounded_fees or ungrounded_thresholds:
        logger.warning(
            "Output Guardrail (SA-97): Ungrounded numeric assertions detected "
            "(fees=%s, thresholds=%s, chunks=%d).",
            ungrounded_fees,
            ungrounded_thresholds,
            len(normalized_chunks),
        )
        caveat = build_ungrounded_fee_disclaimer(lang_code, dialect)
        current_text = current_text.strip() + caveat
        appended_verification_disclaimer = True
        was_modified = True
        if triggered_type is None:
            triggered_type = GuardrailType.UNGROUNDED_FEES
        detail_parts: list[str] = []
        if ungrounded_fees:
            detail_parts.append(f"ungrounded fees: {', '.join(ungrounded_fees)}")
        if ungrounded_thresholds:
            detail_parts.append(
                f"ungrounded admission thresholds: {', '.join(ungrounded_thresholds)}"
            )
        reasons.append(
            f"Numeric grounding mismatch against RAG context ({'; '.join(detail_parts)})."
        )

    # 3. RAG Grounding Verification — Out-of-Range [Source N] & Fabricated Document Citations
    invalid_source_indices: list[int] = []
    fabricated_docs: list[str] = []

    if context_chunks is not None or not effective_has_grounding:
        current_text, invalid_source_indices = _strip_out_of_range_source_refs(
            current_text,
            max_index=len(normalized_chunks),
        )

    if has_chunks or not effective_has_grounding:
        fabricated_docs = _find_fabricated_document_citations(
            current_text,
            chunk_titles=chunk_titles,
            combined_text=combined_chunk_text,
        )

    if invalid_source_indices or fabricated_docs:
        logger.warning(
            "Output Guardrail (SA-97): Fabricated citations detected "
            "(invalid_source_indices=%s, fabricated_docs=%s, chunks=%d).",
            invalid_source_indices,
            fabricated_docs,
            len(normalized_chunks),
        )
        if not appended_verification_disclaimer:
            citation_caveat = build_fabricated_citation_disclaimer(lang_code, dialect)
            current_text = current_text.strip() + citation_caveat
        was_modified = True
        if triggered_type is None:
            triggered_type = GuardrailType.FABRICATED_CITATION
        cit_details: list[str] = []
        if invalid_source_indices:
            cit_details.append(
                "out-of-range markers: "
                + ", ".join(f"[Source {i}]" for i in invalid_source_indices)
            )
        if fabricated_docs:
            cit_details.append(f"unverified documents: {', '.join(fabricated_docs)}")
        reasons.append(f"Fabricated citation detected ({'; '.join(cit_details)}).")

    if was_modified:
        return OutputGuardrailResult(
            status=GuardrailStatus.MODIFIED,
            guardrail_type=triggered_type,
            reason=" ".join(reasons) if reasons else None,
            sanitized_text=current_text,
            was_modified=True,
        )

    return OutputGuardrailResult(
        status=GuardrailStatus.PASSED,
        sanitized_text=reply_text,
        was_modified=False,
    )
