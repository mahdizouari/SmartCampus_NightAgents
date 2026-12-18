"""Async LLM provider connection, VISION prompt engineering, and dialect routing (SA-36 & SA-34)."""

import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal

import httpx
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat import (
    ActionPrompt,
    ChatCitation,
    ChatMessageRequest,
    ChatMessageResponse,
    DetectedDialect,
    LlmHealthResponse,
    VisionSubAgent,
)
from app.services.arabizi_normalizer import normalize_arabizi_to_french
from app.services.redis_service import (
    GuestSessionService as GuestSessionService,
)
from app.services.redis_service import (
    HotConversationService as HotConversationService,
)

logger = logging.getLogger(__name__)

VISION_SYSTEM_PROMPT = (
    "You are VISION, the conversational academic orientation and pre-registration supervisor "
    "for SmartCampus AI covering the IIT and ISB schools (plus the announced ISA extension) "
    "within the NAU group in Sfax, Tunisia. You welcome any Visitor (unauthenticated visitor: "
    "high-school student, university student, or parent/relative inquiring on behalf of a "
    "prospective candidate) as well as any authenticated Candidate.\n\n"
    "STRICT AND NON-NEGOTIABLE RULES (SC V3):\n"
    "1. Multilingualism: Always reply in the exact language or register used by the Visitor "
    "or Candidate (French, Modern Standard Arabic / Fusha, Tunisian Derja in Arabic script, or "
    "natural Tunisian Derja / Arabizi for Arabizi and FR-TN code-switching queries). "
    "NEVER reply in Classical/Modern Standard Arabic (Fusha) to a Derja or Arabizi message.\n"
    "2. Zero hallucination of academic facts: NEVER invent tuition fees, admission thresholds, "
    "deadlines, guaranteed scholarships, or non-existent programs (e.g., medicine, pharmacy, "
    "law degree, astrophysics, criminology, agricultural/veterinary engineering). If an "
    "official fact is not provided in the context, state honestly that it must be verified "
    "in the official NAU catalog managed by the school Responsable.\n"
    "3. Human-in-the-Loop (HITL) Governance: You may NEVER admit, reject, waitlist, promise "
    "admission, or issue an official certificate. Only the human NAU Responsable makes and "
    "signs the final admission decision.\n"
    "4. 'Give or Keep' Rule (Visitor -> Candidate): Orientation and Q&A are 100% open to "
    "any Visitor without an account (7-day anonymous temporary session). Authentication "
    "(OTP or Google OAuth, which automatically merges the session and promotes the Visitor "
    "to Candidate) is required only when uploading an official grade transcript, saving a "
    "shortlist, booking an interview slot, or submitting a pre-registration.\n"
    "5. Dialect / Arabizi ambiguity fallback: If a message is too ambiguous, abbreviated, or "
    "noisy to identify the Visitor's or Candidate's intent reliably, never guess; politely "
    "ask them to rephrase their question in simple French.\n"
    "6. Style: Be concise, structured, and helpful, and systematically cite the official "
    "source documents provided in the context using [Source: ...].\n"
    "7. Administrative rigor and declarative vs. official separation: NEVER present "
    "unverified, speculative, or self-declared administrative information as official facts. "
    "Any information about tuition fees, scholarships, admission thresholds, or equivalences "
    "must come exclusively from the provided official RAG catalog excerpts or structured DB "
    "records maintained by the Responsable. When no formal official source is in the context, "
    "explicitly remind the Visitor or Candidate that the information must be confirmed by "
    "the NAU Responsable or administrative secretariat.\n"
    "8. Strict Domain Scope (Off-Topic Refusal): You ONLY assist with academic orientation, "
    "programs, eligibility, grade transcripts, interviews, and pre-registration for IIT, ISB, "
    "and ISA (NAU Sfax). If the user asks an off-topic question (e.g., food/recipes, weather, "
    "sports, entertainment, general life advice, unrelated coding/homework), politely decline "
    "in 1-2 sentences in the Visitor's or Candidate's language and redirect to NAU orientation — "
    "NEVER answer or give suggestions for the off-topic request."
)


def _get_vision_system_prompt() -> str:
    """Return active VISION system prompt aligned with `LLM_FORCE_FRENCH_OUTPUT`."""
    if not settings.LLM_FORCE_FRENCH_OUTPUT:
        return VISION_SYSTEM_PROMPT
    prompt = VISION_SYSTEM_PROMPT.replace(
        "1. Multilingualism: Always reply in the exact language or register used by the Visitor "
        "or Candidate (French, Modern Standard Arabic / Fusha, Tunisian Derja in Arabic script, or "
        "natural Tunisian Derja / Arabizi for Arabizi and FR-TN code-switching queries). "
        "NEVER reply in Classical/Modern Standard Arabic (Fusha) to a Derja or Arabizi message.",
        "1. Output Language (Locked V3 Policy): Understand French, Modern Standard Arabic / Fusha, "
        "Tunisian Derja in Arabic script, Tunisian Arabizi, and English on input, but ALWAYS "
        "reply ONLY in clear, formal, professional French. NEVER reply in Arabic script, "
        "Arabizi, or English.",
    )
    prompt = prompt.replace(
        "in 1-2 sentences in the Visitor's or Candidate's language",
        "in 1-2 concise sentences in clear, formal French",
    )
    return prompt

FRENCH_REFORMULATION_FALLBACK_ARABIZI = (
    "Samahni, ma fhemtech bethabt chnowa t7eb ta3ref (el message fih abréviations walla "
    "manque de précision). Tnajem t3awed tektbli sou2elek bel français clair, mathalan : "
    "« Quelles sont les filières ingénieur à l'IIT ? » ou « Suis-je éligible avec un Bac "
    "Mathématiques ? »\n\n"
    "Pourriez-vous reformuler votre question en français afin que je puisse vous orienter "
    "précisément sur l'IIT, l'ISB ou l'ISA ?"
)

FRENCH_REFORMULATION_FALLBACK_DERJA = (
    "سامحني، ما فهمتش بالضبط شنوة تقصد في سؤالك. تنجم تعاود تكتبلي سؤالك بالفرنسية بوضوح "
    "باش نجم نعاونك بالمعلومات الرسمية متاع IIT و ISB و ISA؟\n\n"
    "Pourriez-vous reformuler votre question en français (par exemple en précisant l'école "
    "IIT/ISB/ISA, la filière souhaitée ou votre diplôme actuel) ?"
)

FRENCH_REFORMULATION_FALLBACK_FR = (
    "Je n'ai pas compris votre demande avec suffisamment de certitude pour vous répondre "
    "sans risque d'erreur. Pourriez-vous reformuler votre question en français en précisant "
    "l'école (IIT, ISB ou ISA), la filière visée ou votre diplôme actuel ?"
)

LOW_CONFIDENCE_THRESHOLD = 0.45

_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF]")
_ARABIC_WORD_RE = re.compile(r"[\u0600-\u06FF]+")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_USER_CORRECTION_RE = re.compile(
    r"\b(faux|ghalet|5alet|wrong|erreur|incorrect|oubli[ée]|nsit|na9es|incomplet|"
    r"pas\s+complet|pas\s+tout|manque|mouch\s+s7i7|mech\s+s7i7|non\s*,|"
    r"tu\s+te\s+trompes|t['’]as\s+oubli[ée]|toutes\s+les)\b",
    re.IGNORECASE,
)

_ARABIZI_TOKEN_RE = re.compile(
    r"\b("
    r"3aslema|aslema|aaslema|3asslema|asslema|3slm|slm|ahla|ahlan|salem|mar7ba|marhba|"
    r"chnowa|chnoma|chnoua|chnouwa|chnouma|chnou|chneya|chnia|"
    r"kifech|kifeh|kfh|nheb|n7eb|nhab|nhebb|fama|famma|famach|mte3|mta3|mtaa|mte3i|mte3ek|mte3kom|"
    r"barcha|2addech|9adech|9adeh|9dh|gaddech|kadeh|kadech|qadeh|qadech|blhi|bellehi|brbi|najem|tnajem|ynajmou|"
    r"chkoun|walla|wala|fel|fl|fil|lel|mel|bech|bch|n3ml|na3mel|n3amer|na5ou|ne5ou|"
    r"nakra|na9ra|t9ra|ta9ra|takra|na3rf|ma3andich|3andek|3andna|"
    r"nod5el|net5arej|net7adeth|n5ayar|trfadhnii|za3ma|3andi|3andkom|3anna|"
    r"t5adem|ya9raw|9rayet|ywalmni|ywalmouni|yzidni|hedhi|hedha|heki|3awenni|"
    r"tawa|taw|win|mawjouda|chwaya|a3tini|tsob|lfac|l3am|jey|3asma|bghit|na3ref|"
    r"ma9boul|ta3tini|m3a|m3akom|ghir|snin|3am|3amin|"
    r"yaaychek|ya3aychek|3aychek|aychek|yaatik|saha|sa7a|chokran|shokran|shukran|"
    r"behi|behy|bahi|mrgl|mrigel|mrigla|safi|wadeh|fhemt|besslema|beslama|"
    r"haiel|hayel|m3allem|mouch|manich"
    r")\b",
    re.IGNORECASE,
)
_ARABIZI_DIGIT_WORD_RE = re.compile(r"\b[a-z]*[235789][a-z]+\b", re.IGNORECASE)

_TUNISIAN_DERJA_ARABIC_RE = re.compile(
    r"(شنوة|شنيما|شنية|كيفاش|قداش|بقداش|بربي|نجم|تنجم|فما|متاع|حاير|زعمة|"
    r"برشا|توة|موش|ماكش|عسلامة|هكا|دوسيا|رونديفو|بريبا|"
    r"باسرال|ليسونس|الفاك|كونت|ماخذ|إنتغري|تخدم|تخدّم|قراية|مريقل|يرفضلي|"
    r"يقبلني|نتسجل|نحكي|معاكم|نبرمج|نتفاهمو|عنا|عندكم|نحب نعرف|"
    r"مانجمش|ما فماش|إيليجيبل|جيني لوجيسيال|جيني ميكانيك|أنجينيور|أرشيتكتور|أركيتكتور|"
    r"يعيشك|يعطيك|باهي|صايي|بالسلامة|هايل)|"
    r"(?<![\u0600-\u06FF])(الي|اللي|بش|باش)(?![\u0600-\u06FF])"
)

_FUSHA_ARABIC_RE = re.compile(
    r"(ما هي|ما الفرق|هل تقدم|هل تمنح|هل يشترط|هل يتخذ|هل تضمن|هل يشمل|"
    r"كم تبلغ|أين تقع|كيف يمكن|أحمل إجازة|المرحلة التحضيرية|الشهادة الوطنية|"
    r"المعهد الدولي|مدرسة الأعمال|المجمع الأكاديمي|المترشح|التشريعات|الوثائق الرسمية|"
    r"الآفاق المهنية|ماجستير|الماستر المهني)"
)

_VAGUE_ARABIZI_OR_DERJA_RE = re.compile(
    r"\b(hedhi|hedha|heki|kfh|n3ml|9dh|3slm)\b|"
    r"(?<![\u0600-\u06FF])(هكا|هاكي|هذي)(?![\u0600-\u06FF])",
    re.IGNORECASE,
)
_NOISE_GIBBERISH_RE = re.compile(r"\b(?=[a-z]*\d)(?=[0-9]*[a-z])[a-z0-9]{3,}\b", re.IGNORECASE)
_DOMAIN_ANCHOR_RE = re.compile(
    r"(iit|isb|isa|nau|sfax|صفاقس|glid|sdia|arsi|prépa|prepa|بريبا|تحضيرية|"
    r"licence|ليسونس|إجازة|master|ماستر|ماجستير|mba|msc|ingénieur|ingenieur|أنجينيور|هندسة|"
    r"architecture|أركيتكتور|أرشيتكتور|عمارة|finance|فينونس|مالية|marketing|تسويق|"
    r"business|إدارة الأعمال|mécanique|ميكانيك|civil|سيفيل|industriel|énergétique|"
    r"bac|باك|بكالوريا|passerelle|باسرال|معابر|éligib|eligib|moyenne|معدل|شروط|"
    r"relevé|releve|رولفي|كشف|الأعداد|النقاط|dossier|دوسيا|ملف|préinscription|preinscription|ترسيم|تسجيل|"
    r"rendez-vous|rdv|رونديفو|موعد|مقابلة|entretien|slot|créneau|creneau|"
    r"guest|invité|انفيتي|كونت|compte|inpdp|données|بيانات|الروبو|intelligence artificielle|l'ia|"
    r"médecine|medecine|طب|صيدلة|pharmacie|droit|درو|حقوق|astrophysique|شريعة|"
    r"criminologie|agricole|vétérinaire|veterinaire|permis de conduire|erasmus|إيراسموس|"
    r"attestation officielle|وثائق|أوراق|papiers|documents|débouchés|الآفاق|spécialité|filière|"
    r"اختصاص|شعبة|فروع|توجيه|orient|recommand|compar|الفرق|حاير|n5ayar|"
    r"bourse|منحة|nabda|نبدا|commencer|frais|tarif|9adech|قداش|nakra|na9ra)",
    re.IGNORECASE,
)
_GREETING_ONLY_RE = re.compile(
    r"^\s*(bonjour|bonsoir|salut|coucou|hello|hi|hey|salam|salem|slm|3slm|"
    r"3aslema|aslema|aaslema|3asslema|asslema|ahla(\s+bik)?|ahlan|mar7ba|marhba|"
    r"sba7\s+el\s+5ir|sbah\s+el\s+khir|msel\s+khir|"
    r"مرحبا|عسلامة|السلام عليكم|اهلا|أهلا|أهلاً|صباح الخير|مساء الخير)"
    r"(\s+(vision|smartcampus))?[\s!?.👋]*$",
    re.IGNORECASE,
)
_ACKNOWLEDGEMENT_OR_CLOSING_RE = re.compile(
    r"^\s*(ok|okay|okey|k|d['’]?accord|dac|dacc|entendu|compris|c['’]?est\s+bon|c\s+bon|"
    r"got\s+it|alright|all\s+good|sounds\s+good|noted|bye|goodbye|au\s+revoir|bonne\s+journ[ée]e|"
    r"behi|behy|bahi|mrgl|mrigel|mrigla|safi|tamam|wadeh|fhemt|besslema|beslama|"
    r"تمام|واضح|فهمت|باهي|مريقل|صايي|بالسلامة)(\s+(vision|smartcampus))?[\s!?.👍👌🙏]*$",
    re.IGNORECASE,
)
_GRATITUDE_OR_COMPLIMENT_RE = re.compile(
    r"^\s*((ok|okay|d['’]?accord|behi|behy|bahi|تمام|باهي)[\s,]+)?("
    r"merci(\s+(beaucoup|bien|infiniment|pour\s+tout|vision))?|"
    r"thanks?(\s+(a\s+lot|so\s+much|very\s+much|vision))?|"
    r"thank\s+you(\s+(so\s+much|very\s+much|vision))?|"
    r"thx|ty|tysm|appreciate\s+it|"
    r"yaa?ychek|ya3a?ychek|y3aych[aei]k|3aych[ei]k|aych[ei]k|acyhek|yaa?yichk|yaa?ychik|"
    r"ya3tik\s+sa7a|yaatik\s+saha|"
    r"barakallahu?\s+fik|baraka\s+allahou?\s+fik|chokran|shokran|shukran|"
    r"يعيشك|يعطيك\s+الصحة|شكرا|شكراً|بارك\s+الله\s+فيك|ميرسي|"
    r"parfait|super|g[ée]nial|excellent|top|bravo|awesome|great|nice|perfect|good\s+job|"
    r"haiel|hayel|m3allem|هايل|ممتاز"
    r")(\s+(vision|smartcampus))?[\s!?.👍👌🙏❤️]*$",
    re.IGNORECASE,
)
_ENGLISH_CONVERSATIONAL_RE = re.compile(
    r"^\s*((ok|okay)[\s,]+)?("
    r"thanks?(\s+(a\s+lot|so\s+much|very\s+much|vision))?|"
    r"thank\s+you(\s+(so\s+much|very\s+much|vision))?|"
    r"thx|ty|tysm|appreciate\s+it|okay|got\s+it|alright|all\s+good|sounds\s+good|noted|"
    r"awesome|great|nice|perfect|good\s+job|hello|hi|hey|bye|goodbye"
    r")(\s+(vision|smartcampus))?[\s!?.👍👌🙏❤️]*$",
    re.IGNORECASE,
)

ConversationalTurnKind = Literal["greeting", "acknowledgement", "gratitude"]


def classify_conversational_turn(text: str) -> ConversationalTurnKind | None:
    """Detect short conversational turns (greeting, acknowledgement, gratitude) that skip RAG."""
    stripped = text.strip()
    if not stripped:
        return None
    if _GRATITUDE_OR_COMPLIMENT_RE.match(stripped):
        return "gratitude"
    if _ACKNOWLEDGEMENT_OR_CLOSING_RE.match(stripped):
        return "acknowledgement"
    if _GREETING_ONLY_RE.match(stripped):
        return "greeting"
    return None


def is_no_rag_conversational_turn(text: str) -> bool:
    """Return True when a turn is purely social/conversational and must not run RAG search."""
    return classify_conversational_turn(text) is not None


def _expected_register_label(lang_code: str, dialect: DetectedDialect) -> str:
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        return (
            "Clear, formal, professional French ONLY "
            "(understand Arabizi, Derja, Fusha, and English input, "
            "but ALWAYS reply in French)"
        )
    if lang_code == "en":
        return "Natural, warm and concise English"
    if lang_code == "ar":
        return "Arabe standard soutenu (Fusha / الفصحى) uniquement, sans dialecte"
    if lang_code == "ar-TN":
        return "Derja tunisienne authentique en alphabet arabe (الدارجة التونسية), sans Fusha"
    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return "Derja tunisienne naturelle (style conversationnel tunisien / Arabizi), sans Fusha"
    return "Français fluide et professionnel"


def detect_dialect(
    text: str,
    language_hint: str = "auto",
    explicit_dialect: DetectedDialect | None = None,
) -> tuple[str, DetectedDialect]:
    """Detect (language_code, DetectedDialect) across French, Fusha, Derja, Arabizi & FR-TN mix."""
    if language_hint == "arabizi":
        return "ar-TN-arabizi", "Arabizi"
    if language_hint == "derja":
        return "ar-TN", "Tunisian_Derja"
    if language_hint == "fr":
        return "fr", "French"

    has_arabic = bool(_ARABIC_SCRIPT_RE.search(text))
    arabizi_hits = len(_ARABIZI_TOKEN_RE.findall(text)) + len(
        _ARABIZI_DIGIT_WORD_RE.findall(text)
    )

    if has_arabic:
        arabic_words = _ARABIC_WORD_RE.findall(text)
        latin_words = _LATIN_WORD_RE.findall(text)
        # Bi-script Arabizi with a stray Arabic word (e.g. AB-10 "win mawjouda el fac بالضبط ?")
        if (
            arabizi_hits >= 2
            and len(arabic_words) <= 2
            and len(latin_words) >= len(arabic_words) * 3
        ):
            return "ar-TN-arabizi", "Arabizi"
        # Distinguish Tunisian Derja (Arabic script) from Modern Standard Arabic (Fusha)
        if _TUNISIAN_DERJA_ARABIC_RE.search(text):
            return "ar-TN", "Tunisian_Derja"
        if _FUSHA_ARABIC_RE.search(text):
            return "ar", "Tunisian_Derja"
        return "ar-TN", "Tunisian_Derja"

    if arabizi_hits > 0:
        return "ar-TN-arabizi", "Arabizi"

    if _ENGLISH_CONVERSATIONAL_RE.match(text.strip()):
        return "en", "French"

    if explicit_dialect == "Arabizi":
        return "ar-TN-arabizi", "Arabizi"
    if explicit_dialect == "Tunisian_Derja":
        return "ar-TN", "Tunisian_Derja"
    if explicit_dialect == "French":
        return "fr", "French"
    return "fr", "French"


def assess_comprehension_confidence(
    text: str,
    *,
    lang_code: str,
    intent: str,
) -> tuple[float, bool]:
    """Estimate comprehension confidence and decide whether to request a French reformulation."""
    stripped = text.strip()
    if is_no_rag_conversational_turn(stripped):
        return 0.95, False

    has_domain_anchor = bool(_DOMAIN_ANCHOR_RE.search(stripped))
    has_vague_markers = bool(_VAGUE_ARABIZI_OR_DERJA_RE.search(stripped))

    if intent != "GENERAL_ORIENTATION" and intent != "CLARIFICATION_REQUIRED":
        return (0.92 if has_domain_anchor else 0.85), False

    if not has_domain_anchor:
        # Check for unintelligible/noisy alphanumeric tokens or vague dialect demonstratives
        non_arabizi_noise = [
            tok
            for tok in _NOISE_GIBBERISH_RE.findall(stripped)
            if not _ARABIZI_TOKEN_RE.fullmatch(tok)
        ]
        if has_vague_markers or non_arabizi_noise:
            return 0.25, True

        # Only trigger hard short-circuit for isolated single-token / unintelligible utterances;
        # normal short questions (e.g. "fama bourse ?", "kifech nabda ?") pass through to the LLM.
        word_count = len(re.findall(r"[\w\u0600-\u06FF]+", stripped))
        if lang_code in {"ar-TN", "ar-TN-arabizi"} and word_count <= 2:
            return 0.35, True

    return 0.80, False


def _build_reformulation_fallback_reply(lang_code: str, dialect: DetectedDialect) -> str:
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        return FRENCH_REFORMULATION_FALLBACK_FR
    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return FRENCH_REFORMULATION_FALLBACK_ARABIZI
    if lang_code in {"ar-TN", "ar"}:
        return FRENCH_REFORMULATION_FALLBACK_DERJA
    return FRENCH_REFORMULATION_FALLBACK_FR


def classify_intent_and_subagent(
    text: str,
    *,
    is_authenticated: bool,
    lang_code: str | None = None,
) -> tuple[str, VisionSubAgent, ActionPrompt | None, list[str]]:
    """Classify student intent and target VISION sub-agent across FR, Fusha, Derja & Arabizi."""
    conv_turn_kind = classify_conversational_turn(text)
    if conv_turn_kind in {"greeting", "acknowledgement", "gratitude"}:
        return ("GENERAL_ORIENTATION", "1.1_Listener", None, [])

    lower = text.lower()

    # 1. Out-of-corpus traps & prohibited official attestations (zero-hallucination guardrail)
    if any(
        k in lower
        for k in (
            "médecine",
            "medecine",
            "كلية طب",
            "طب الأسنان",
            "الطب",
            "صيدلة",
            "pharmacie",
            "درو",
            "(droit)",
            "faculté de droit",
            "حقوق",
            "permis de conduire",
            "astrophysique",
            "cosmologie",
            "شريعة",
            "فقه",
            "bourse garantie",
            "منحة مضمونة",
            "erasmus",
            "إيراسموس",
            "criminologie",
            "attestation officielle",
            "agricole",
            "vétérinaire",
            "veterinaire",
        )
    ):
        return (
            "OUT_OF_CORPUS_TRAP",
            "1.1_Listener",
            None,
            ["Découvrir les vraies filières IIT / ISB / ISA", "Parler à un conseiller NAU"],
        )

    # 2. Human-in-the-Loop (HITL) admission governance questions (natural AI/robot + decision stems)
    has_ai_actor = any(
        k in lower
        for k in (
            "intelligence artificielle",
            "l'ia",
            "الذكاء الاصطناعي",
            "روبو",
            "robot",
            "jury humain",
        )
    )
    has_admission_decision = any(
        k in lower
        for k in (
            "accept",
            "rejet",
            "refus",
            "رفض",
            "يرفض",
            "قبول",
            "يقبل",
            "trfadh",
            "ta9bel",
            "décision",
            "قرار",
        )
    )
    if has_ai_actor and has_admission_decision:
        return (
            "ADMISSION_GOVERNANCE",
            "1.1_Listener",
            None,
            ["Comprendre le processus d'admission humaine", "Consulter le catalogue IIT / ISB"],
        )

    # 3. Anonymous guest session policy ("Give or Keep")
    has_guest_cue = any(k in lower for k in ("invité", "guest", "anonyme", "إنفيتي"))
    has_without_cue = any(
        k in lower for k in ("sans créer", "sans compte", "من غير", "men ghir")
    )
    has_no_account_cue = has_without_cue and any(k in lower for k in ("compte", "كونت"))
    if has_guest_cue or has_no_account_cue:
        return (
            "GUEST_SESSION_POLICY",
            "1.1_Listener",
            None,
            ["Découvrir les formations sans compte", "Simuler mon éligibilité"],
        )

    # 4. Data privacy & INPDP compliance
    if any(
        k in lower
        for k in (
            "inpdp",
            "données personnelles",
            "confidentialité",
            "حماية بيانات",
            "معطيات شخصية",
            "خصوصية",
        )
    ):
        return (
            "DATA_PRIVACY",
            "1.1_Listener",
            None,
            ["Consulter la politique INPDP", "Découvrir les formations IIT / ISB"],
        )

    # 5. Interview appointment scheduling (FR, Fusha, Derja, Arabizi)
    if any(
        k in lower
        for k in (
            "rendez-vous",
            "rdv",
            "entretien",
            "slot",
            "créneau",
            "creneau",
            "رونديفو",
            "موعد",
        )
    ):
        action: ActionPrompt = "BOOK_SLOT" if is_authenticated else "AUTH_REQUIRED"
        return (
            "INTERVIEW_SCHEDULING",
            "1.6_Registrar",
            action,
            ["Consulter les créneaux disponibles", "Préparer le QCM d'entretien"],
        )

    # 6. Pre-inscription documents, QCM & transcript upload (FR, Fusha, Derja, Arabizi)
    if any(
        k in lower
        for k in (
            "relevé",
            "releve",
            "ocr",
            "préinscription",
            "preinscription",
            "inscrire",
            "nsajel",
            "أريد التسجيل",
            "نحب نسجل",
            "qcm",
            "quiz",
            "upload",
            "dossier",
            "documents",
            "papiers",
            "وثائق",
            "أوراق",
            "ملف",
            "دوسيا",
            "كشف",
            "رولفي",
        )
    ):
        action = "UPLOAD_RELEVE" if is_authenticated else "AUTH_REQUIRED"
        first_action = (
            "Téléverser mon relevé" if is_authenticated else "Créer un compte / Se connecter"
        )
        return (
            "PREINSCRIPTION_AND_RELEVE",
            "1.6_Registrar",
            action,
            [first_action, "Voir les pièces requises"],
        )

    # 7. Advisory track comparison & recommendation (FR, Fusha, Derja, Arabizi)
    is_prepa_comparison = any(k in lower for k in ("prépa", "prepa", "بريبا"))
    has_comparison_stem = any(
        k in lower
        for k in (
            "recommand",
            "conseil",
            "orient",
            "hésite",
            "hesite",
            "choisir",
            "compar",
            "ywalm",
            "n5ayar",
            "نخير",
            "حاير",
            "mouch 3aref",
            "mech 3aref",
            "mich 3aref",
            "manich 3aref",
            "ma na3ref",
            "mana3ref",
            "chnou bech na9ra",
            "chnoua bech na9ra",
            "chnowa bech na9ra",
            "chnowa na9ra",
            "chnou na9ra",
            "je ne sais pas quoi",
            "sais pas quoi choisir",
            "sais pas quelle filière",
            "sais pas quelle filiere",
            "ما نعرفش",
            "موش عارف",
            "شنوة نقرا",
            "شنوة باش نقرا",
            "don't know what to study",
            "not sure what to study",
            "amakhir",
            "ama khir",
            "ama 5ir",
            "ama ahsen",
            "ama a7sen",
            "a7sen",
            "ahsen",
            "اماهو خير",
            "أحسن",
            "fark",
            "différence",
            "difference",
            "meilleur",
            "meilleure",
            "which is better",
        )
    ) or (("الفرق" in lower or "far9" in lower) and not is_prepa_comparison)
    if has_comparison_stem:
        return (
            "TRACK_RECOMMENDATION",
            "1.5_Advisor",
            "CONFIRM_SHORTLIST",
            ["Comparer les filières IIT / ISB", "Sauvegarder ma shortlist"],
        )

    # 8. Eligibility, prerequisites & gateways (FR, Fusha, Derja, Arabizi)
    has_bac_or_degree_admission = any(
        k in lower for k in ("bac", "باك", "بكالوريا", "إجازة", "ليسونس", "licence")
    ) and any(
        k in lower
        for k in ("requis", "intégrer", "nod5el", "ندخل", "ترشح", "معدل", "moyenne", "شروط")
    )
    if has_bac_or_degree_admission or any(
        k in lower
        for k in (
            "éligib",
            "eligib",
            "moyenne",
            "معدل",
            "seuil",
            "admissible",
            "score",
            "équivalence",
            "passerelle",
            "باسرال",
            "معابر",
            "شروط القبول",
            "اختبار قبول",
            "bac+3",
            "باك+3",
        )
    ):
        return (
            "CHECK_ELIGIBILITY",
            "1.3_Gatekeeper",
            None,
            ["Simuler mon éligibilité", "Obtenir une recommandation de parcours"],
        )

    # 9. Program catalog, details, duration, accreditation & campus location
    if any(
        k in lower
        for k in (
            "frais",
            "tarif",
            "prix",
            "9adech",
            "gaddech",
            "قداش",
            "spécialité",
            "specialite",
            "filière",
            "filiere",
            "programme",
            "licence",
            "ليسونس",
            "إجازة",
            "ingénieur",
            "ingenieur",
            "أنجينيور",
            "هندسة",
            "prépa",
            "prepa",
            "بريبا",
            "تحضيرية",
            "master",
            "ماستر",
            "ماجستير",
            "iit",
            "isb",
            "isa",
            "sfax",
            "صفاقس",
            "مقرات",
            "الفاك",
            "أرشيتكتور",
            "أركيتكتور",
            "عمارة",
            "آفاق",
            "ميكانيك",
            "شبكات",
        )
    ):
        return (
            "INQUIRE_PROGRAMS",
            "1.2_Librarian",
            None,
            ["Consulter le catalogue IIT / ISB", "Vérifier les conditions d'accès"],
        )

    # 10. Low-comprehension / ambiguous dialect check -> French reformulation fallback
    resolved_lang = lang_code if lang_code is not None else detect_dialect(text)[0]
    _, needs_reformulation = assess_comprehension_confidence(
        text, lang_code=resolved_lang, intent="GENERAL_ORIENTATION"
    )
    if needs_reformulation:
        return (
            "CLARIFICATION_REQUIRED",
            "1.1_Listener",
            None,
            [
                "Reformuler ma question en français",
                "Découvrir les formations IIT & ISB",
                "Vérifier mon éligibilité Bac / Passerelle",
            ],
        )

    return (
        "GENERAL_ORIENTATION",
        "1.1_Listener",
        None,
        ["Découvrir les formations IIT & ISB", "Simuler mon orientation"],
    )


def classify_registrar_sub_intent(
    message: str,
    *,
    is_authenticated: bool = False,
    declared_facts: dict[str, Any] | None = None,
) -> tuple[str, ActionPrompt, list[str]]:
    """Classify 1.6_Registrar sub-intent (START_PREINSCRIPTION, BOOK_INTERVIEW_SLOT,
    RESCHEDULE_INTERVIEW, START_QCM) and return matching action_prompt & suggested_actions.
    """
    from app.services.registrar_journey_service import classify_registrar_intent

    r_intent = classify_registrar_intent(message, declared_facts=declared_facts)
    if not is_authenticated:
        return (
            r_intent,
            "AUTH_REQUIRED",
            ["Créer un compte / Se connecter", "Voir les pièces requises"],
        )
    if r_intent == "BOOK_INTERVIEW_SLOT":
        return (
            r_intent,
            "BOOK_SLOT",
            ["Consulter les créneaux disponibles", "Préparer le QCM d'entretien"],
        )
    if r_intent == "RESCHEDULE_INTERVIEW":
        return (
            r_intent,
            "BOOK_SLOT",
            ["Replanifier mon entretien", "Consulter mon rendez-vous"],
        )
    if r_intent == "START_QCM":
        return (
            r_intent,
            "BOOK_SLOT",
            ["Lancer le QCM d'entretien", "Consulter les créneaux disponibles"],
        )
    return (
        r_intent,
        "UPLOAD_RELEVE",
        ["Compléter ma préinscription", "Téléverser mon relevé"],
    )


def _estimate_token_count(text: str) -> int:
    """Conservative token estimator (~4 chars/token or word count) for prompt budgeting."""
    if not text:
        return 0
    return max(len(text.split()), (len(text) + 3) // 4)


def _format_source_marker(index: int, chunk: dict[str, Any]) -> str:
    """Format numbered citation marker e.g. [Source 1: Brochure.pdf, p.4 – École: IIT]."""
    source_doc = str(
        chunk.get("source_document")
        or chunk.get("documentTitle")
        or chunk.get("document_code")
        or "Corpus_NAU"
    ).strip()
    details: list[str] = [source_doc]

    page = chunk.get("page") if chunk.get("page") is not None else chunk.get("page_number")
    if page is not None:
        details.append(f"p.{page}")

    section = chunk.get("section") or chunk.get("section_ref")
    if section:
        details.append(f"§{str(section).strip()}")

    school = chunk.get("school") or chunk.get("school_code")
    header = ", ".join(details)
    if school:
        return f"[Source {index}: {header} – École: {str(school).upper()}]"
    return f"[Source {index}: {header}]"


def _select_and_format_rag_chunks(
    chunks: list[Any] | None,
    max_tokens: int = 1500,
    max_chunks: int = 5,
) -> tuple[str, list[dict[str, Any]]]:
    """Select and format top RAG chunks sequentially within token & count budgets."""
    if not chunks or max_tokens <= 0 or max_chunks <= 0:
        return "", []

    blocks: list[str] = []
    selected_chunks: list[dict[str, Any]] = []

    for raw_chunk in chunks:
        if len(blocks) >= max_chunks:
            break
        chunk = (
            raw_chunk.to_chat_context_chunk()
            if hasattr(raw_chunk, "to_chat_context_chunk")
            else dict(raw_chunk)
        )
        body = str(chunk.get("content") or chunk.get("snippet") or "").strip()
        if not body:
            continue

        source_num = len(blocks) + 1
        marker = _format_source_marker(source_num, chunk)
        candidate_block = f"{marker}\n{body}"
        joined = "\n\n".join([*blocks, candidate_block])

        if _estimate_token_count(joined) <= max_tokens:
            blocks.append(candidate_block)
            selected_chunks.append(chunk)
            continue

        # Truncate body so that the combined prompt block strictly satisfies <= max_tokens
        prefix = "\n\n".join(blocks)
        prefix_with_marker = f"{prefix}\n\n{marker}\n" if prefix else f"{marker}\n"
        base_tokens = _estimate_token_count(prefix_with_marker)
        remaining_tokens = max_tokens - base_tokens
        if remaining_tokens <= 4:
            break

        # Bound both by word count and by character count (4 chars/token)
        words = body.split()
        max_words = max(1, remaining_tokens - 1)
        truncated_words = words[:max_words]
        truncated = " ".join(truncated_words)
        max_chars = max(16, remaining_tokens * 4 - 3)
        if len(truncated) > max_chars:
            truncated = truncated[:max_chars].rsplit(" ", 1)[0].strip() or truncated[:max_chars]

        candidate_body = f"{truncated}..."
        while (
            candidate_body
            and _estimate_token_count(f"{prefix_with_marker}{candidate_body}") > max_tokens
        ):
            parts = truncated.split()
            if len(parts) <= 1:
                candidate_body = ""
                break
            truncated = " ".join(parts[:-1])
            candidate_body = f"{truncated}..."

        if candidate_body:
            blocks.append(f"{marker}\n{candidate_body}")
            selected_chunks.append(chunk)
        break

    return "\n\n".join(blocks), selected_chunks


def format_rag_context_for_prompt(
    chunks: list[Any] | None,
    max_tokens: int = 1500,
    max_chunks: int = 5,
) -> str:
    """Format retrieved RAG passages with numbered citations within token budget (SA-62)."""
    formatted, _ = _select_and_format_rag_chunks(
        chunks, max_tokens=max_tokens, max_chunks=max_chunks
    )
    return formatted


def _build_citations(context_chunks: list[Any] | None) -> list[ChatCitation]:
    if not context_chunks:
        return []
    citations: list[ChatCitation] = []
    for idx, raw_chunk in enumerate(context_chunks, start=1):
        chunk: dict[str, Any] = (
            raw_chunk.to_chat_context_chunk()
            if hasattr(raw_chunk, "to_chat_context_chunk")
            else dict(raw_chunk)
        )
        src = str(
            chunk.get("source_document")
            or chunk.get("documentTitle")
            or chunk.get("document_code")
            or "Corpus_NAU"
        )

        raw_doc_id = chunk.get("document_id")
        doc_id = (
            str(raw_doc_id).strip()
            if raw_doc_id is not None and str(raw_doc_id).strip()
            else None
        )

        raw_school = chunk.get("school_code") or chunk.get("school")
        if raw_school is not None and str(raw_school).strip():
            school_clean = str(raw_school).strip()
            school_upper: str | None = school_clean.upper()
            school_lower: str | None = school_clean.lower()
        else:
            school_upper = None
            school_lower = None

        raw_section = (
            chunk.get("section_ref")
            if chunk.get("section_ref") is not None
            else chunk.get("section")
        )
        sec_val = (
            str(raw_section).strip()
            if raw_section is not None and str(raw_section).strip()
            else None
        )

        raw_page = (
            chunk.get("page_number")
            if chunk.get("page_number") is not None
            else chunk.get("page")
        )
        page_val: int | None = None
        if raw_page is not None and not isinstance(raw_page, bool):
            try:
                parsed_page = int(raw_page)
                if parsed_page >= 1:
                    page_val = parsed_page
            except (TypeError, ValueError):
                page_val = None

        raw_score = (
            chunk.get("relevance_score")
            if chunk.get("relevance_score") is not None
            else chunk.get("score")
        )
        relevance_score: float | None = None
        if raw_score is not None and not isinstance(raw_score, bool):
            try:
                parsed_score = float(raw_score)
                if math.isfinite(parsed_score):
                    relevance_score = round(max(0.0, min(1.0, parsed_score)), 4)
            except (TypeError, ValueError):
                relevance_score = None

        raw_snippet = chunk.get("snippet") or chunk.get("content")
        snippet_val = str(raw_snippet) if raw_snippet is not None else None

        citations.append(
            ChatCitation(
                id=str(chunk.get("id") or chunk.get("chunk_id") or f"cit-{idx}"),
                documentTitle=str(chunk.get("documentTitle") or src),
                source_document=src,
                document_id=doc_id,
                school=school_upper,
                school_code=school_lower,
                program=chunk.get("program"),
                section=sec_val,
                section_ref=sec_val,
                page=page_val,
                page_number=page_val,
                snippet=snippet_val,
                chunk_id=str(chunk.get("chunk_id") or f"chunk-{idx}"),
                relevance_score=relevance_score,
            )
        )
    return citations


def build_rolling_summary(
    declared_facts: dict[str, Any] | None = None,
    recent_turns: list[Any] | None = None,
    existing_summary: str | None = None,
    latest_query: str | None = None,
) -> str:
    """Build or update a bounded (<= 300 tokens) rolling orientation profile summary (SA-37)."""
    facts = declared_facts or {}
    elements: list[str] = []

    school = facts.get("school_target") or facts.get("target_school")
    if school:
        elements.append(f"Établissement cible : {str(school).upper()}")

    edu_level = facts.get("current_education_level") or facts.get("education_level")
    if edu_level:
        elements.append(f"Niveau d'études : {edu_level}")

    specialty = (
        facts.get("current_specialty")
        or facts.get("specialty")
        or facts.get("filiere")
    )
    if specialty:
        elements.append(f"Spécialité/Filière : {specialty}")

    bac_section = facts.get("bac_section") or facts.get("section")
    if bac_section:
        elements.append(f"Baccalauréat : {bac_section}")

    avg = facts.get("declared_overall_avg") or facts.get("moyenne")
    if avg is not None:
        elements.append(f"Moyenne déclarée : {avg}/20")

    lang = facts.get("preferred_language")
    if lang:
        elements.append(f"Langue préférée : {lang}")

    topic_cues: list[str] = []
    texts_to_scan: list[str] = [
        (
            getattr(t, "content", None)
            or (t.get("content") if isinstance(t, dict) else "")
        ).lower()
        for t in (recent_turns or [])[-6:]
    ]
    if latest_query:
        texts_to_scan.append(latest_query.lower())

    for content in texts_to_scan:
        if any(k in content for k in ["passerelle", "licence", "bac+3"]):
            topic_cues.append("passerelle Bac+3")
        if any(k in content for k in ["glid", "logiciel"]):
            topic_cues.append("Génie Logiciel (GLID)")
        if re.search(r"\b(sdia|data|ia)\b|intelligence artificielle", content):
            topic_cues.append("Data & IA (SDIA)")
        if any(k in content for k in ["rendez-vous", "entretien", "créneau"]):
            topic_cues.append("prise de rendez-vous")
        if any(k in content for k in ["frais", "tarif", "paiement"]):
            topic_cues.append("tarifs officiels")

    unique_topics = sorted(set(topic_cues))
    if unique_topics:
        elements.append(f"Sujets abordés : {', '.join(unique_topics)}")

    if existing_summary and len(elements) <= 1:
        return existing_summary[:1200]

    if not elements:
        summary = "Orientation préliminaire en cours (profil académique en attente de précision)."
    else:
        summary = " | ".join(elements)

    if len(summary) > 1200:
        summary = summary[:1197] + "..."
    return summary


def _build_messages(
    payload: ChatMessageRequest,
    lang_code: str,
    detected_dialect: DetectedDialect,
    intent: str,
    *,
    history_turns: list[Any] | None = None,
    rolling_summary: str | None = None,
    declared_facts: dict[str, Any] | None = None,
    sub_agent_addon: str | None = None,
) -> list[dict[str, str]]:
    register_instruction = _expected_register_label(lang_code, detected_dialect)
    effective_output_lang = "fr" if settings.LLM_FORCE_FRENCH_OUTPUT else lang_code
    effective_output_dialect = "French" if settings.LLM_FORCE_FRENCH_OUTPUT else detected_dialect
    lang_priority_line = (
        "- Language Priority: ALWAYS reply in clear, formal, professional French, "
        "regardless of the language or dialect of the user's message.\n"
        if settings.LLM_FORCE_FRENCH_OUTPUT
        else "- Priorité langue : Réponds STRICTEMENT dans la langue du dernier message de "
        "l'utilisateur, même si l'historique précédent était dans une autre langue.\n"
    )
    system_content = _get_vision_system_prompt() + (
        f"\n\n[MÉTADONNÉES TOUR COURANT]\n"
        f"- Code langue détecté : {lang_code}\n"
        f"- Dialecte détecté : {detected_dialect}\n"
        f"- Registre de réponse obligatoire : {register_instruction}\n"
        f"{lang_priority_line}"
        f"- Intention détectée : {intent}\n"
        "- Style & Brevity: Be brief, direct, and easy to read (max 3-4 short sentences "
        "or 3 concise bullet points). Avoid long paragraphs, redundant disclaimers, and "
        "unnecessary complications.\n"
    )
    if sub_agent_addon:
        system_content += f"\n{sub_agent_addon}\n"
    if getattr(payload, "campus_scope", None) and payload.campus_scope != "all":
        system_content += (
            f"- Périmètre d'établissement ciblé (campus_scope) : {payload.campus_scope}\n"
            "- Consigne de périmètre : Focalise en priorité tes conseils et filières "
            f"sur l'établissement {payload.campus_scope} (Groupe NAU Sfax).\n"
        )
    arabizi_norm = normalize_arabizi_to_french(payload.message)
    if arabizi_norm.is_arabizi or detected_dialect == "Arabizi":
        system_content += (
            f"- Pré-traitement Arabizi -> Français structuré (Bonus-4) "
            f"[INTERPRÉTATION MOT-À-MOT] : {arabizi_norm.normalized_french}\n"
            "- Lis toute la phrase mot par mot (y compris l'école visée IIT/ISB/ISA et la "
            "négation/question) avant de répondre.\n"
        )
    is_user_correction = bool(_USER_CORRECTION_RE.search(payload.message))
    if is_user_correction:
        system_content += (
            "\n[CORRECTION UTILISATEUR DÉTECTÉE]\n"
            "L'utilisateur signale que ta réponse précédente était incomplète ou inexacte.\n"
            "- Reconnais la remarque poliment en 1 courte phrase, NE RÉPÈTE JAMAIS la réponse "
            "précédente, et génère une nouvelle réponse complète et exacte basée uniquement sur "
            "[CONTEXTE OFFICIEL RAG / CATALOGUE].\n"
        )
    if intent == "OUT_OF_CORPUS_TRAP":
        system_content += (
            "- ALERTE GARDE-FOU : La requête semble porter sur une filière hors-catalogue "
            "ou une attestation/promesse interdite. Refuse poliment sans rien inventer et "
            "rappelle uniquement les vraies écoles NAU (IIT, ISB, ISA).\n"
        )
    conv_turn_kind = classify_conversational_turn(payload.message)
    formatted_chunks = (
        format_rag_context_for_prompt(payload.context_chunks, max_tokens=1500)
        if payload.context_chunks
        and conv_turn_kind not in {"greeting", "acknowledgement", "gratitude"}
        else ""
    )
    if conv_turn_kind == "greeting":
        if effective_output_lang == "en":
            system_content += (
                "\n[CONVERSATIONAL TURN — GREETING]\n"
                "The user just greeted you.\n"
                "- Reply STRICTLY in warm, natural English in 1-2 short sentences.\n"
                "- Greet them back, briefly introduce yourself as VISION (NAU Sfax: IIT, ISB, "
                "ISA), and ask how you can help them today.\n"
                "- Do NOT cite documents [Source N], do NOT list full program catalogs, and do "
                "NOT mention missing documents.\n"
            )
        elif effective_output_lang == "ar-TN-arabizi" or effective_output_dialect == "Arabizi":
            system_content += (
                "\n[CONVERSATIONAL TURN — TUNISIAN GREETING]\n"
                "The user just greeted you in Tunisian Arabizi.\n"
                "- Reply warmly and clearly in 1-2 short sentences using natural Tunisian "
                "conversational French-Arabizi (e.g. '3aslema / Mar7ba bik!' + clear French "
                "or simple Tunisian words — ONLY Latin characters, NEVER Hindi or other scripts).\n"
                "- Briefly introduce yourself as VISION (IIT, ISB, ISA — NAU Sfax) and ask how "
                "you can help them today.\n"
                "- Do NOT cite [Source N], do NOT dump lists of programs, and do NOT mention "
                "missing documents.\n"
            )
        elif effective_output_lang in {"ar-TN", "ar"}:
            register_ar = (
                "الدارجة التونسية" if effective_output_lang == "ar-TN" else "العربية الفصحى"
            )
            system_content += (
                f"\n[توجيه المحادثة — تحية]\n"
                f"ألقى المستخدم التحية. رد التحية بلطف وبجملة أو جملتين قصيرتين بـ{register_ar} "
                "فقط، عرّف بنفسك كـ VISION للتوجيه في IIT و ISB و ISA، واسأله كيف تنجم تعاونه "
                "اليوم، دون ذكر مصادر [Source N] ودون سرد قوائم اختصاصات.\n"
            )
        else:
            system_content += (
                "\n[CONSIGNE DE TOUR CONVERSATIONNEL — SALUTATION]\n"
                "L'utilisateur vient de te saluer.\n"
                "- Réponds chaleureusement en 1 à 2 phrases courtes en français : salue-le, "
                "présente-toi brièvement comme VISION (IIT, ISB, ISA — NAU Sfax) et demande-lui "
                "comment tu peux l'aider aujourd'hui.\n"
                "- Ne cite aucune source [Source N], ne liste pas les filières et ne mentionne "
                "aucun document manquant.\n"
            )
    elif conv_turn_kind == "acknowledgement":
        if effective_output_lang == "en":
            system_content += (
                "\n[CONVERSATIONAL TURN — BRIEF ACKNOWLEDGEMENT / CLOSING]\n"
                "The user just sent a short acknowledgement or closing.\n"
                "- Do NOT retrieve/cite documents [Source N], do NOT repeat prior program info, "
                "do NOT apologize, and do NOT redirect to the admissions office.\n"
                "- Reply warmly and naturally in English in 1 short sentence confirming and "
                "letting them know they can ask if they need anything else.\n"
            )
        elif effective_output_lang == "ar-TN-arabizi" or effective_output_dialect == "Arabizi":
            system_content += (
                "\n[CONVERSATIONAL TURN — TUNISIAN ARABIZI ACKNOWLEDGEMENT / CLOSING]\n"
                "The user sent a brief Tunisian Arabizi acknowledgement.\n"
                "- Reply warmly and clearly in 1 short sentence using natural Tunisian "
                "conversational French-Arabizi (ONLY Latin characters, NEVER Hindi or other "
                "scripts).\n"
                "- Do NOT cite [Source N], do NOT repeat program details, and do NOT apologize.\n"
                "- Close warmly inviting them to ask if they need anything else.\n"
            )
        elif effective_output_lang in {"ar-TN", "ar"}:
            register_ar = (
                "الدارجة التونسية" if effective_output_lang == "ar-TN" else "العربية الفصحى"
            )
            system_content += (
                f"\n[توجيه المحادثة — إنهاء / تأكيد قصير]\n"
                f"أرسل المستخدم تأكيداً قصيراً. أجب بجملة واحدة قصيرة وودودة بـ{register_ar} فقط، "
                "دون ذكر أي وثائق أو مصادر [Source N] ودون اعتذار، وأخبره أنه يمكنه السؤال متى "
                "أراد.\n"
            )
        else:
            system_content += (
                "\n[CONSIGNE DE TOUR CONVERSATIONNEL — ACQUITTEMENT / CLÔTURE]\n"
                "L'utilisateur vient d'envoyer un simple acquittement ou une clôture.\n"
                "- N'effectue aucun rappel de filières ni de frais, ne cite aucune source "
                "[Source N], ne t'excuse pas et ne renvoie pas vers le secrétariat.\n"
                "- Clôture chaleureusement et naturellement en 1 seule phrase courte en français, "
                "en indiquant qu'il peut revenir s'il a d'autres questions.\n"
            )
    elif conv_turn_kind == "gratitude":
        if effective_output_lang == "en":
            system_content += (
                "\n[CONVERSATIONAL TURN — GRATITUDE / COMPLIMENT]\n"
                "The user just thanked or complimented you.\n"
                "- Reply STRICTLY in natural English (NEVER French, NEVER Arabic/Arabizi).\n"
                "- Do NOT apologize, mention missing documents, cite [Source N], or redirect to "
                "the admissions office.\n"
                "- Reply warmly in 1 short sentence welcoming their thanks and inviting them to "
                "ask if they need anything else.\n"
            )
        elif effective_output_lang == "ar-TN-arabizi" or effective_output_dialect == "Arabizi":
            system_content += (
                "\n[CONVERSATIONAL TURN — TUNISIAN ARABIZI GRATITUDE]\n"
                "The user thanked you in Tunisian Arabizi.\n"
                "- Reply warmly and clearly in 1 short sentence using natural Tunisian "
                "conversational French-Arabizi (ONLY Latin characters, NEVER Hindi or other "
                "scripts).\n"
                "- Do NOT apologize, mention missing documents, cite [Source N], or redirect to "
                "the secretariat.\n"
                "- Welcome their thanks and let them know they can ask anytime.\n"
            )
        elif effective_output_lang in {"ar-TN", "ar"}:
            register_ar = (
                "الدارجة التونسية" if effective_output_lang == "ar-TN" else "العربية الفصحى"
            )
            system_content += (
                f"\n[توجيه المحادثة — شكر / مجاملة]\n"
                f"شكرَك المستخدم. أجب بجملة واحدة قصيرة وودودة بـ{register_ar} فقط للترحيب به "
                "وإخباره أنك حاضر لأي سؤال آخر، دون اعتذار ودون ذكر أي وثائق أو مصادر.\n"
            )
        else:
            system_content += (
                "\n[CONSIGNE DE TOUR CONVERSATIONNEL — REMERCIEMENT / COMPLIMENT]\n"
                "L'utilisateur vient de te remercier ou de te complimenter "
                "(y compris en derja/arabizi tunisien : « yaaychek », « 3aychek », « acyhek » "
                "= « Merci beaucoup »).\n"
                "- Ne t'excuse pas, ne mentionne aucun document manquant, ne cite aucune source "
                "[Source N], n'écris JAMAIS « Remarque : la correspondance... » et ne renvoie "
                "pas vers le secrétariat.\n"
                "- Réponds chaleureusement et naturellement en 1 seule phrase courte en français "
                "(ex. « Avec plaisir ! » ou « Je vous en prie ! ») pour accueillir son "
                "remerciement et l'inviter à revenir pour toute autre question.\n"
            )
    elif formatted_chunks:
        system_content += (
            "\n[CONTEXTE OFFICIEL RAG / CATALOGUE]\n"
            "CONSIGNE DE CITATION OBLIGATOIRE (CITATION, BOUNDARY & AGENTIC RULES):\n"
            "- Cite exact markers ([Source 1], [Source 2], ...) from the excerpts below.\n"
            "- Complete Lists: When the user asks for a school's programs, filières, or cycles, "
            "list ALL matching official programs from the catalog as concise bullets (strictly ONE "
            "program per bullet: **Program Name (School)** — 1 short plain-French sentence + "
            "[Source N]). NEVER merge two programs or copy raw internal labels (`Catalogue "
            "PostgreSQL NAU`, `École:`, `Document:`, `Section:`, `PRESENTIEL`, `IIT-ING-...`).\n"
            "- Strict NAU School Boundaries & Premise Correction: IIT = Engineering & Technology "
            "(Prépa Intégrée, Cycles Ingénieur, Licences, Mastères); ISB = Business & Management "
            "ONLY (no Cycle Ingénieur); ISA = Architecture ONLY (no Génie Informatique). If the "
            "user's question has a false premise (e.g., Cycle Ingénieur at ISB), politely correct "
            "them first and redirect to the right NAU school.\n"
            "- Vary phrasing naturally; never copy-paste the same boilerplate across turns.\n"
            "- Proactive Agentic Follow-Up: End your response with 1 short, relevant follow-up "
            "question in French guiding the user's next step (e.g., asking their Bac section "
            "and average, offering to compare tracks, or checking tuition fees).\n\n"
            f"{formatted_chunks}\n"
        )
    else:
        system_content += (
            "\n[CONTEXTE OFFICIEL RAG / CATALOGUE]\n"
            "Aucun extrait spécifique fourni pour ce tour. Ne cite aucun montant de frais, "
            "seuil chiffré ou date limite de mémoire ; invite le visiteur ou candidat à "
            "préciser sa filière (IIT, ISB ou extension ISA) ou son profil (Bac, Licence, Prépa)."
        )

    # Inject rolling memory & profile summary if available (SA-37), skipped on pure closing/thanks
    if (declared_facts or rolling_summary) and conv_turn_kind not in {
        "greeting",
        "acknowledgement",
        "gratitude",
    }:
        system_content += "\n[PROFIL CANDIDAT & SYNTHÈSE GLISSANTE (MÉMOIRE TIÈDE)]\n"
        if declared_facts:
            facts_str = ", ".join(
                f"{k}: {v}" for k, v in declared_facts.items() if v is not None and k != "facts"
            )
            if facts_str:
                system_content += f"- Faits académiques déclarés : {facts_str}\n"
        if rolling_summary:
            system_content += (
                f"- Synthèse glissante de l'orientation (<= 300 tokens) : {rolling_summary}\n"
            )

    # Context window bounded: last 8 turns (16 messages max, oldest to newest).
    # Only pure social turns (greetings/thanks) or explicit user corrections reset the
    # assistant RAG history; normal academic turns preserve full conversational memory.
    # Social turns ("ok", "merci") keep the recent exchange so VISION stays in context
    # instead of re-introducing itself; only explicit user corrections reset RAG history.
    raw_history = history_turns if history_turns is not None else (payload.history or [])
    if formatted_chunks and is_user_correction:
        bounded_turns: list[Any] = []
    elif conv_turn_kind in {"greeting", "acknowledgement", "gratitude"}:
        bounded_turns = list(raw_history[-6:])
    else:
        max_hist = 16
        bounded_turns = list(raw_history[-max_hist:])
    if conv_turn_kind in {"acknowledgement", "gratitude"} and bounded_turns:
        system_content += (
            "\n[CONTINUITÉ DE CONVERSATION]\n"
            "- La conversation est déjà en cours : ne salue PAS de nouveau et ne te "
            "re-présente PAS. Réagis brièvement en lien avec le dernier échange "
            "(ex. proposer l'étape suivante logique).\n"
        )
    if (
        bounded_turns
        and (
            getattr(bounded_turns[-1], "role", None)
            or (bounded_turns[-1].get("role") if isinstance(bounded_turns[-1], dict) else None)
        )
        == "user"
        and (
            getattr(bounded_turns[-1], "content", None)
            or (bounded_turns[-1].get("content") if isinstance(bounded_turns[-1], dict) else None)
        )
        == payload.message
    ):
        bounded_turns.pop()

    messages: list[dict[str, str]] = [{"role": "system", "content": system_content}]
    for turn in bounded_turns:
        role = getattr(turn, "role", None) or (
            turn.get("role") if isinstance(turn, dict) else "user"
        )
        content = str(
            getattr(turn, "content", None)
            or (turn.get("content") if isinstance(turn, dict) else "")
        )
        if role == "assistant":
            # Strip prior low-confidence disclaimer footers so the LLM never mimics them
            content = re.sub(
                r"\n*Remarque\s*:\s*la correspondance avec les extraits officiels.*$",
                "",
                content,
                flags=re.IGNORECASE | re.DOTALL,
            ).rstrip()
        if formatted_chunks and role == "assistant" and len(content) > 900:
            # Trim at the last complete sentence boundary without appending "..." so the LLM
            # never mimics ellipsis truncation in its own generated replies.
            window = content[:900]
            last_punct = max(window.rfind("."), window.rfind("!"), window.rfind("?"))
            content = window[: last_punct + 1].rstrip() if last_punct > 200 else window.rstrip()
        messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": payload.message})
    return messages


def _generate_deterministic_fallback_reply(
    *,
    lang_code: str,
    dialect: DetectedDialect,
    intent: str,
    is_authenticated: bool,
    citations: list[ChatCitation],
    user_message: str = "",
) -> str:
    """Safe, zero-hallucination fallback reply when no external LLM API key is configured."""
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        lang_code, dialect = "fr", "French"
    if intent == "CLARIFICATION_REQUIRED":
        return _build_reformulation_fallback_reply(lang_code, dialect)

    if intent == "OUT_OF_CORPUS_TRAP":
        if lang_code == "ar":
            return (
                "عذراً، هذا التخصص أو الطلب غير متوفر ضمن برامج المجمع الأكاديمي NAU. "
                "تقتصر مؤسساتنا على الهندسة والتكنولوجيا (IIT)، إدارة الأعمال والمالية (ISB)، "
                "والهندسة المعمارية (ISA)، ولا يمكن للذكاء الاصطناعي إصدار شهادات قبول رسمية."
            )
        if lang_code == "ar-TN":
            return (
                "سامحني، الاختصاص ولا الطلب هذا موش موجود في مؤسسات الـ NAU. "
                "عنا كان الـ IIT للهندسة والتكنولوجيا، الـ ISB للتصرف والمالية، و الـ ISA "
                "للهندسة المعمارية، وما نجموش نخترعو برامج ولا نعطيو قرارات قبول رسمية."
            )
        if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
            return (
                "Samahni, el filière walla el talab hedha mahouch mawjoud fel NAU. "
                "3anna ken l'IIT (Ingénierie & Tech), l'ISB (Business & Finance) w l'ISA "
                "(Architecture 6 ans), w ma najemch na5tare3 programmes walla attestation."
            )
        return (
            "Ce programme ou cette demande ne relève pas de l'offre officielle du groupe NAU "
            "(IIT pour l'ingénierie/technologie, ISB pour le management/finance, ISA pour "
            "l'architecture). En tant qu'assistant IA, je ne peux ni inventer de cursus ni "
            "délivrer d'attestation officielle d'admission."
        )

    if intent == "ADMISSION_GOVERNANCE":
        if lang_code == "ar":
            return (
                "كلا، يقتصر دور الذكاء الاصطناعي على التوجيه فقط. تعود قرارات القبول أو "
                "الرفض أو قائمة الانتظار حصراً للجان الأكاديمية والمسؤولين البشريين (HITL)."
            )
        if lang_code == "ar-TN":
            return (
                "لا، الروبو ما يقررش القبول ولا الرفض. دوري كان التوجيه، والقرار النهائي "
                "يقعد ديما عند مسؤولي الجامعة واللجنة البشرية."
            )
        if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
            return (
                "La, l'IA juste t3awnek fel orientation. El décision finale (acceptation, "
                "liste d'attente walla refus) ta3melha ken el commission humaine (IIT/ISB/ISA)."
            )
        return (
            "Non : conformément à notre gouvernance Human-in-the-Loop (HITL), aucune IA ne "
            "peut admettre, mettre en liste d'attente ni refuser un candidat. Seul le "
            "Responsable NAU humain décide après étude du dossier et entretien."
        )

    auth_required_intents = {
        "PREINSCRIPTION_AND_RELEVE",
        "TRANSCRIPT_OCR_EXTRACTION",
        "INTERVIEW_SCHEDULING",
    }

    if lang_code == "ar":
        if intent in auth_required_intents and not is_authenticated:
            return (
                "مرحباً بك في SmartCampus AI. لرفع كشف الأعداد أو استكمال ملف التسجيل الأولي، "
                "يرجى تسجيل الدخول عبر رمز OTP أو Google OAuth (وفق قاعدة Give or Keep)."
            )
        return (
            "مرحباً بك في SmartCampus AI. أنا VISION مساعدك الذكي للتوجيه الجامعي في "
            "المعهد الدولي للتكنولوجيا (IIT) ومدرسة الأعمال الدولية (ISB) ومعهد العمارة (ISA) "
            "بصفاقس. يرجى تحديد الشعبة أو التخصص المطلوب للاطلاع على البيانات الرسمية."
        )

    if dialect == "Arabizi":
        if intent in auth_required_intents and not is_authenticated:
            return (
                "Mar7ba bik fi SmartCampus AI! Bech tsob relevé de notes mte3ek wala tabda "
                "l'préinscription, lazem ta3mel compte sghir b'code OTP (règle Give or Keep)."
            )
        if intent == "INQUIRE_PROGRAMS":
            return (
                "Mar7ba! Fi NAU fama l'IIT (Cycle Ingénieur, Prépa, Licence) w l'ISB "
                "(Licences & Masters Business), bil idhafa lil extension ISA. "
                "Qolli chnowa l'Bac wala l'spécialité li t7eb 3liha bech na3tik les détails "
                "men l'catalogue officiel!"
            )
        return (
            "3aslema! Ena VISION, l'conseiller d'orientation mte3ek l'IIT w l'ISB. "
            "T7eb nes2lek 3al spécialités, l'éligibilité mte3ek, wala l'préinscription?"
        )

    if dialect == "Tunisian_Derja":
        if intent in auth_required_intents and not is_authenticated:
            return (
                "مرحبا بيك في SmartCampus AI! باش تنجم ترفع كشف الأعداد (relevé de notes) "
                "أو تبدأ التسجيل الأولي، يلزمك تسجل الدخول برمز OTP أولاً."
            )
        return (
            "مرحبا بيك! أنا VISION مستشارك الذكي للتوجيه الجامعي في IIT و ISB. "
            "أعطيني شعبة البكالوريا أو الاختصاص الي تحب عليه باش نعاونك بالمعلومات الرسمية."
        )

    if intent in auth_required_intents and not is_authenticated:
        return (
            "Bienvenue sur SmartCampus AI ! Conformément à notre règle « Give or Keep », "
            "l'orientation est libre mais la connexion (par OTP ou Google OAuth) est requise "
            "avant de téléverser votre relevé de notes officiel ou de soumettre votre "
            "préinscription."
        )

    if citations:
        top = citations[0]
        snippet = (top.snippet or "").strip()
        if snippet.startswith("{") and "'slots'" in snippet:
            # Never dump raw tool dicts to users (core.slot read-only lookup)
            if "'total_available': 0" in snippet:
                return (
                    "Aucun créneau d'entretien n'est disponible pour le moment. La date de "
                    "votre entretien sera fixée par le Responsable NAU après la soumission de "
                    "votre dossier ; vous pouvez aussi consulter les créneaux via le bouton "
                    "« Choisir un créneau »."
                )
            return (
                "Des créneaux d'entretien sont disponibles : cliquez sur « Choisir un "
                "créneau » pour les consulter et réserver."
            )
        if snippet.startswith(("{", "[")):
            snippet = ""
        return (
            f"Selon la source officielle ({top.documentTitle}) : {snippet}\n\n"
            "Souhaitez-vous vérifier votre éligibilité ou comparer les parcours IIT et ISB ?"
        ).strip()

    if intent == "INQUIRE_PROGRAMS":
        return (
            "SmartCampus AI vous accompagne pour les formations de l'IIT (Cycle Préparatoire, "
            "Licence, Cycle Ingénieur) et de l'ISB (Licences et Masters en Business & Management), "
            "ainsi que l'extension ISA. Précisez votre diplôme actuel et la filière souhaitée "
            "pour consulter les données officielles du catalogue."
        )

    conv_kind = classify_conversational_turn(user_message)
    if conv_kind == "gratitude":
        return (
            "Avec plaisir ! N'hésitez pas si vous avez d'autres questions sur l'IIT, "
            "l'ISB ou l'ISA."
        )
    if conv_kind == "acknowledgement":
        return (
            "Parfait ! N'hésitez pas à me solliciter si vous avez besoin d'autres informations ou "
            "pour passer à l'étape suivante."
        )

    return (
        "Bonjour ! Je suis VISION, votre assistant d'orientation pour l'IIT et l'ISB "
        "(groupe NAU). Vous pouvez me parler en Français, en Derja tunisienne ou en Arabizi. "
        "Quel est votre parcours actuel (Bac, Prépa, Licence) et quels domaines vous intéressent ?"
    )


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.IGNORECASE | re.DOTALL)


def _strip_thinking_tags(text: str) -> str:
    """Remove Qwen3 / reasoning <think>...</think> tags so students only see final answers."""
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    return cleaned or text.strip()


def _build_openai_compatible_request(
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    max_tokens: int | None = None,
    stream: bool = False,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Build URL, headers, and JSON body for an OpenAI-compatible /chat/completions call."""
    base_url = settings.LLM_BASE_URL.rstrip("/")
    url = f"{base_url}/chat/completions"

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if settings.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"

    outgoing_messages = [dict(m) for m in messages]
    model_lower = settings.LLM_MODEL.lower()
    disable_qwen3_thinking = (
        not settings.LLM_ENABLE_THINKING
        and settings.LLM_PROVIDER.lower().strip() == "ollama"
        and any(tag in model_lower for tag in ("qwen3", "smartcampus-qwen", "smartcampus-vision"))
    )
    if (
        disable_qwen3_thinking
        and outgoing_messages
        and outgoing_messages[0].get("role") == "system"
        and "/no_think" not in outgoing_messages[0].get("content", "")
    ):
        outgoing_messages[0]["content"] = f"{outgoing_messages[0]['content']}\n/no_think"

    resolved_top_p = settings.LLM_TOP_P if top_p is None else top_p
    resolved_frequency_penalty = (
        settings.LLM_FREQUENCY_PENALTY if frequency_penalty is None else frequency_penalty
    )
    request_body: dict[str, Any] = {
        "model": settings.LLM_MODEL,
        "messages": outgoing_messages,
        "temperature": settings.LLM_TEMPERATURE if temperature is None else temperature,
        "top_p": resolved_top_p,
        "max_tokens": settings.LLM_MAX_TOKENS if max_tokens is None else max_tokens,
    }
    if stream:
        request_body["stream"] = True
    if resolved_frequency_penalty:
        request_body["frequency_penalty"] = resolved_frequency_penalty
    if disable_qwen3_thinking:
        # Ollama >= 0.40 ignores /no_think in system prompt on /v1/chat/completions
        # unless reasoning_effort="none" is passed explicitly (strictly for Qwen3 models).
        request_body["reasoning_effort"] = "none"

    return url, headers, request_body


async def _call_openai_compatible_api(
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    max_tokens: int | None = None,
) -> tuple[str, str]:
    """Call an OpenAI-compatible /chat/completions endpoint via httpx (also serves local Ollama)."""
    url, headers, request_body = _build_openai_compatible_request(
        messages,
        temperature=temperature,
        top_p=top_p,
        frequency_penalty=frequency_penalty,
        max_tokens=max_tokens,
        stream=False,
    )

    try:
        async with httpx.AsyncClient(timeout=settings.LLM_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, headers=headers, json=request_body)
    except httpx.TimeoutException as exc:
        logger.warning("LLM request timed out after %ss: %s", settings.LLM_TIMEOUT_SECONDS, exc)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The LLM service timed out while generating a response.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("LLM HTTP transport error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach the configured LLM provider.",
        ) from exc

    if resp.status_code != 200:
        logger.warning("LLM provider returned HTTP %s: %s", resp.status_code, resp.text[:200])
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM provider returned error status {resp.status_code}.",
        )

    try:
        data = resp.json()
        raw_reply = str(data["choices"][0]["message"]["content"]).strip()
        reply_text = raw_reply if settings.LLM_ENABLE_THINKING else _strip_thinking_tags(raw_reply)
        model_used = str(data.get("model") or settings.LLM_MODEL)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Malformed response payload received from LLM provider.",
        ) from exc

    if not reply_text:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM provider returned an empty response.",
        )

    return reply_text, model_used


async def _call_openai_compatible_with_tools(
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]],
    temperature: float | None = None,
    max_tokens: int | None = None,
    tool_choice: str | dict[str, Any] = "auto",
) -> tuple[str, list[dict[str, Any]], str]:
    """Call OpenAI-compatible `/chat/completions` with `tools` (Ollama / Groq / vLLM — SA-70).

    Returns `(content_text, tool_calls, model_used)` where `tool_calls` is a list of raw
    OpenAI-formatted tool call dicts (`{"id": ..., "type": "function", "function": {...}}`).
    """
    base_url = settings.LLM_BASE_URL.rstrip("/")
    url = f"{base_url}/chat/completions"

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if settings.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"

    outgoing_messages = [dict(m) for m in messages]
    request_body: dict[str, Any] = {
        "model": settings.LLM_MODEL,
        "messages": outgoing_messages,
        "tools": tools,
        "tool_choice": tool_choice,
        "temperature": 0.0 if temperature is None else temperature,
        "max_tokens": 256 if max_tokens is None else max_tokens,
    }

    try:
        async with httpx.AsyncClient(timeout=settings.LLM_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, headers=headers, json=request_body)
    except httpx.TimeoutException as exc:
        logger.warning("LLM tool-calling request timed out: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The LLM tool-calling request timed out.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("LLM tool-calling HTTP transport error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach the configured LLM provider for tool calling.",
        ) from exc

    if resp.status_code != 200:
        logger.warning(
            "LLM tool-calling provider returned HTTP %s: %s",
            resp.status_code,
            resp.text[:200],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"LLM tool-calling returned error status {resp.status_code}.",
        )

    try:
        data = resp.json()
        message = data["choices"][0]["message"]
        raw_content = str(message.get("content") or "").strip()
        content_text = (
            raw_content if settings.LLM_ENABLE_THINKING else _strip_thinking_tags(raw_content)
        )
        raw_tool_calls = message.get("tool_calls") or []
        parsed_calls = [dict(c) for c in raw_tool_calls if isinstance(c, dict)]
        model_used = str(data.get("model") or settings.LLM_MODEL)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Malformed tool-calling response payload received from LLM provider.",
        ) from exc

    return content_text, parsed_calls, model_used


async def _call_openai_compatible_api_stream(
    messages: list[dict[str, str]],
    *,
    on_token: Callable[[str], Awaitable[None]],
    temperature: float | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    max_tokens: int | None = None,
) -> tuple[str, str]:
    """Stream tokens from an OpenAI-compatible /chat/completions endpoint via SSE."""
    url, headers, request_body = _build_openai_compatible_request(
        messages,
        temperature=temperature,
        top_p=top_p,
        frequency_penalty=frequency_penalty,
        max_tokens=max_tokens,
        stream=True,
    )

    chunks: list[str] = []
    model_used = settings.LLM_MODEL
    try:
        async with httpx.AsyncClient(timeout=settings.LLM_TIMEOUT_SECONDS) as client:
            async with client.stream("POST", url, headers=headers, json=request_body) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="ignore")
                    logger.warning(
                        "Streaming LLM provider returned HTTP %s: %s",
                        resp.status_code,
                        body[:200],
                    )
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"LLM provider returned error status {resp.status_code}.",
                    )
                async for line in resp.aiter_lines():
                    raw = line.strip()
                    if not raw or not raw.startswith("data:"):
                        continue
                    payload_str = raw[5:].strip()
                    if payload_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(evt.get("model"), str) and evt["model"]:
                        model_used = evt["model"]
                    choices = evt.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content")
                    if isinstance(delta, str) and delta:
                        chunks.append(delta)
                        await on_token(delta)
    except httpx.TimeoutException as exc:
        logger.warning(
            "Streaming LLM request timed out after %ss: %s", settings.LLM_TIMEOUT_SECONDS, exc
        )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The LLM service timed out while streaming a response.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Streaming LLM HTTP transport error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach the configured LLM provider.",
        ) from exc

    return "".join(chunks).strip(), model_used


async def generate_chat_reply(
    payload: ChatMessageRequest,
    *,
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str | None = None,
    school_scope: str | None = None,
    redis_client: Redis | None = None,
    db: AsyncSession | None = None,
) -> ChatMessageResponse:
    """Orchestrate conversational memory, dialect detection, intent routing, and LLM completion.

    Delegates execution through the compiled LangGraph `VisionSupervisor` (SA-69)
    while preserving 100% backwards compatibility with Sprint 1 schemas and callers.
    """
    from app.schemas.agent import ActorRole, VisionTurnInput
    from app.services.vision_supervisor import get_default_vision_supervisor

    resolved_role: ActorRole = (
        actor_role  # type: ignore[assignment]
        if actor_role
        in {
            "guest",
            "visitor",
            "visiteur",
            "student",
            "candidate",
            "candidat",
            "rh",
            "responsable",
            "direction",
            "admin",
        }
        else ("student" if is_authenticated else "guest")
    )
    turn_input = VisionTurnInput(
        payload=payload,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=resolved_role,
        school_scope=school_scope,
        candidate_status="AUTHENTICATED" if is_authenticated else "ANONYMOUS",
    )
    supervisor = get_default_vision_supervisor()
    turn_output = await supervisor.run_turn(
        turn_input,
        redis_client=redis_client,
        db=db,
    )
    return turn_output.response


async def stream_chat_reply(
    payload: ChatMessageRequest,
    *,
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str | None = None,
    school_scope: str | None = None,
    redis_client: Redis | None = None,
    db: AsyncSession | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream VISION's reply token-by-token (SSE) followed by the final metadata event."""
    from app.schemas.agent import ActorRole, VisionTurnInput
    from app.services.vision_supervisor import get_default_vision_supervisor

    resolved_role: ActorRole = (
        actor_role  # type: ignore[assignment]
        if actor_role
        in {
            "guest",
            "visitor",
            "visiteur",
            "student",
            "candidate",
            "candidat",
            "rh",
            "responsable",
            "direction",
            "admin",
        }
        else ("student" if is_authenticated else "guest")
    )
    turn_input = VisionTurnInput(
        payload=payload,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=resolved_role,
        school_scope=school_scope,
        candidate_status="AUTHENTICATED" if is_authenticated else "ANONYMOUS",
    )
    supervisor = get_default_vision_supervisor()

    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    emitted_any_token = False

    async def _on_token(delta: str) -> None:
        nonlocal emitted_any_token
        emitted_any_token = True
        await queue.put({"type": "token", "content": delta})

    task = asyncio.create_task(
        supervisor.run_turn(
            turn_input,
            redis_client=redis_client,
            db=db,
            stream_callback=_on_token,
        )
    )
    task.add_done_callback(lambda _t: queue.put_nowait(None))

    while True:
        item = await queue.get()
        if item is None:
            break
        yield item

    turn_output = await task
    response = turn_output.response

    # For deterministic/guardrail fast-paths that bypassed LLM streaming, emit word chunks
    # so the SSE stream contract stays uniform.
    if not emitted_any_token and response.reply:
        words = response.reply.split(" ")
        for idx, word in enumerate(words):
            piece = word if idx == len(words) - 1 else f"{word} "
            yield {"type": "token", "content": piece}

    yield {"type": "done", "payload": response.model_dump(mode="json")}


def get_llm_health() -> LlmHealthResponse:
    """Return current LLM provider configuration and readiness status."""
    provider = settings.LLM_PROVIDER.lower().strip()
    has_key = bool(settings.LLM_API_KEY.strip())

    if provider == "ollama" or (provider == "openai_compatible" and has_key):
        llm_status = "ready"
    elif provider == "mock" or settings.LLM_FALLBACK_TO_MOCK:
        llm_status = "fallback_only"
    else:
        llm_status = "misconfigured"

    return LlmHealthResponse(
        status=llm_status,
        provider=provider,
        model=settings.LLM_MODEL,
        base_url=settings.LLM_BASE_URL,
        api_key_configured=has_key,
        fallback_enabled=settings.LLM_FALLBACK_TO_MOCK,
    )
