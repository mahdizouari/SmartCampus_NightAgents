"""Tunisian Arabizi to structured French normalization and pre-processing module (Bonus-4).

Translates and normalizes Tunisian Arabizi tokens and phonetic digit substitutions:
- 3 -> ع ('ain)
- 7 -> ح (7a)
- 9 -> ق (qaf)
- 5 -> خ (kha)
- 2 -> ء / أ (hamza)

Preserves academic and numeric entities intact (Bac+3, Bac+5, L1-L3, M1-M2, 1ère, 2ème, 3ème,
grades 15.75, years 2026-2027, fees 7500 DT).
Translates common Derja conversational tokens into clean structured French for LLM ingestion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

# Phonetic character mapping for Arabizi words
PHONETIC_ARABIZI_MAP: dict[str, str] = {
    "3": "ع",
    "7": "ح",
    "9": "ق",
    "5": "خ",
    "2": "ء",
}

# Regex protecting academic and numeric figures from phonetic digit substitution
_ACADEMIC_NUMBER_PROTECT_RE = re.compile(
    r"\b("
    r"bac\s*\+[1-9]|"
    r"[lms][1-6]|"
    r"\d+(?:[èe]re|[èe]me|er|nd|nde)|"
    r"\d{1,2}[.,]\d{1,2}|"
    r"\d{4}-\d{4}|"
    r"\d{4}/\d{4}|"
    r"\d+(?:\s*(?:dt|tnd|eur|dinars?|dt/an|ans?|mois))|"
    r"iit|isb|isa|nau|lmd|glid|sdia|arsi|gec|gem|gte"
    r")\b",
    re.IGNORECASE,
)

# Multi-word Tunisian Arabizi expressions to normalize in a pre-tokenization phrase pass
MULTI_WORD_ARABIZI_LEXICON: dict[str, tuple[str, str]] = {
    "men ghir": ("sans", "من غير"),
    "min ghir": ("sans", "من غير"),
    "el kol": ("tous", "الكل"),
}

# Core dictionary mapping common Tunisian Arabizi tokens to structured French expressions
# (Pure French words such as merci, prepa, releve, bourse are excluded to prevent false positives)
ARABIZI_TO_FRENCH_LEXICON: dict[str, str] = {
    # Salutations & formules de politesse
    "3aslema": "bonjour",
    "aslema": "bonjour",
    "aaslema": "bonjour",
    "3slm": "bonjour",
    "slm": "bonjour",
    "mar7ba": "bienvenue",
    "marhba": "bienvenue",
    "bellehi": "s'il vous plaît",
    "blhi": "s'il vous plaît",
    "brbi": "s'il vous plaît",
    "yechmik": "merci",
    # Mots interrogatifs
    "chnowa": "qu'est-ce que",
    "chnoma": "quelles sont",
    "chnoua": "qu'est-ce que",
    "chnouwa": "qu'est-ce que",
    "chnouma": "quelles sont",
    "chniyya": "quelle est",
    "kifech": "comment",
    "kifeh": "comment",
    "kfh": "comment",
    "9adech": "combien coûtent",
    "gaddech": "combien coûtent",
    "2addech": "combien coûtent",
    "win": "où se trouve",
    "fayn": "où se trouve",
    "chkoun": "qui",
    "wa9tech": "quand",
    "wa9tah": "quand",
    "za3ma": "est-ce que",
    # Existants & quantificateurs
    "fama": "y a-t-il",
    "famach": "y a-t-il",
    "barcha": "beaucoup",
    "chwaya": "un peu",
    "kol": "chaque",
    # Verbes courants
    "n7eb": "je souhaite",
    "nheb": "je souhaite",
    "nhebb": "je souhaite",
    "t7eb": "vous souhaitez",
    "theb": "vous souhaitez",
    "najem": "puis-je",
    "tnajem": "pouvez-vous",
    "ynajem": "peut-on",
    "ynajmou": "peuvent-ils",
    "nod5el": "intégrer",
    "nodkhel": "intégrer",
    "nod5lou": "intégrer",
    "net5arej": "obtenir mon diplôme",
    "netkharej": "obtenir mon diplôme",
    "na5ou": "obtenir",
    "ne5ou": "obtenir",
    "ne5dhou": "obtenir",
    "tsob": "déposer",
    "nsob": "déposer",
    "n3amer": "remplir",
    "n3amel": "postuler",
    "ywalmni": "me convient",
    "ywalmouni": "me conviennent",
    "n5ayar": "choisir",
    "nkhtar": "choisir",
    "ta9bel": "acceptez-vous",
    "ya9blou": "acceptent-ils",
    "trfadh": "refusez-vous",
    "trfadhnii": "me refusez-vous",
    "na3ref": "savoir",
    "ta3rfou": "savez-vous",
    "a3tini": "donnez-moi",
    "ta3tini": "donnez-moi",
    # Prépositions, pronoms & conjonctions
    "mte3": "de",
    "mta3": "de",
    "mte3i": "mon",
    "mte3ek": "votre",
    "mte3kom": "votre",
    "fel": "dans le",
    "fi": "à",
    "mel": "de",
    "men": "de",
    "lel": "pour le",
    "bech": "pour",
    "bch": "pour",
    "5ater": "parce que",
    "khater": "parce que",
    "w": "et",
    "wala": "ou",
    "wela": "ou",
    "walla": "ou",
    "behi": "d'accord",
    "esma3ni": "écoutez-moi",
    "esmaani": "écoutez-moi",
    "isma3ni": "écoutez-moi",
    "famechi": "y a-t-il",
    "fammachi": "y a-t-il",
    "famech": "y a-t-il",
    "tarali": "pouvez-vous me dire",
    "chfama": "qu'y a-t-il",
    "chfamma": "qu'y a-t-il",
    "ghalet": "faux",
    "5alet": "faux",
    "nsit": "vous avez oublié",
    "na9es": "incomplet",
    "mouch": "ne pas",
    "mech": "ne pas",
    "tawa": "actuellement",
    "taw": "maintenant",
    "3andi": "j'ai",
    "3andkom": "vous avez",
    "3anna": "nous avons",
    "hedha": "ceci",
    "hedhi": "cette",
    "heki": "cela",
    "ken": "seulement",
    "ghir": "sans",
    # Termes académiques et temporels tunisiens
    "lfac": "la faculté",
    "l3am": "l'année",
    "snin": "années",
    "3am": "année",
    "3amin": "deux ans",
    "ne9ra": "étudier",
    "na9ra": "étudier",
    "na9raw": "étudier",
    "9raya": "études",
    "fech": "quelle filière",
    "fesh": "quelle filière",
    "tensahni": "me conseillez-vous",
    "tensa7ni": "me conseillez-vous",
    "m3alim": "frais de scolarité",
    "ma3alim": "frais de scolarité",
    "chrout": "conditions d'admission",
    "chorout": "conditions d'admission",
    "chourout": "conditions d'admission",
    "mo3adel": "moyenne",
    "mou3adel": "moyenne",
    "tasjil": "inscription",
    "tarsim": "inscription",
    "9boul": "admission",
    "9oboul": "admission",
    "man7a": "bourse",
    "manha": "bourse",
    "ta5assos": "spécialité",
    "takhassos": "spécialité",
    "takwin": "formation",
    "cho3ba": "filière",
    "rolvi": "relevé de notes",
    "roulvi": "relevé de notes",
    "basrel": "passerelle",
    "passrel": "passerelle",
    "briba": "cycle préparatoire",
    "lisans": "licence",
    "lisance": "licence",
    "ijaza": "licence",
    "handasa": "ingénieur",
    "handassa": "ingénieur",
    "i3lamiya": "informatique",
    "afa9": "débouchés",
    "afe9": "débouchés",
}


@dataclass(frozen=True)
class ArabiziNormalizationResult:
    """Result of Arabizi normalization and translation to structured French."""

    original_text: str
    is_arabizi: bool
    normalized_french: str
    transliterated_arabic: str
    detected_tokens: list[str] = field(default_factory=list)


def is_arabizi_text(text: str) -> bool:
    """Return True if text contains Tunisian Arabizi tokens or phonetic digits."""
    # Mask protected academic entities (L1-L3, 3ème, Bac+3, etc.) before checking
    cleaned = _ACADEMIC_NUMBER_PROTECT_RE.sub(" ", text)

    # Check multi-word Arabizi phrases first (e.g. men ghir)
    for phrase in MULTI_WORD_ARABIZI_LEXICON:
        if re.search(rf"\b{re.escape(phrase)}\b", cleaned, re.IGNORECASE):
            return True

    words = re.findall(r"[A-Za-z0-9']+", cleaned.lower())
    for word in words:
        if word in ARABIZI_TO_FRENCH_LEXICON:
            return True
        if re.search(r"[a-z]+[23579][a-z]*|[a-z]*[23579][a-z]+", word):
            return True
    return False


def transliterate_phonetic_arabizi_word(word: str) -> str:
    """Substitute Arabizi phonetic numbers (3, 7, 9, 5, 2) with Arabic characters within a word."""
    # Check if word is purely an academic or numeric entity (e.g. Bac+3, L3, 3ème, 15, 2026)
    if re.fullmatch(
        r"bac\+[1-9]|[lms][1-6]|\d+(?:[èe]re|[èe]me|er)?|\d+",
        word,
        re.IGNORECASE,
    ):
        return word

    result = []
    for char in word:
        result.append(PHONETIC_ARABIZI_MAP.get(char, char))
    return "".join(result)


def normalize_arabizi_to_french(text: str) -> ArabiziNormalizationResult:
    """Convert Tunisian Arabizi message into clean, structured French text for LLM pre-processing.

    Protects academic figures (e.g. Bac+3, L3, 3ème, 15.75, 2026-2027, 7500 DT).
    Normalizes Arabizi phrases (e.g. men ghir -> sans) and tokens into clear French syntax.
    """
    if not text or not text.strip():
        return ArabiziNormalizationResult(
            original_text=text,
            is_arabizi=False,
            normalized_french="",
            transliterated_arabic="",
            detected_tokens=[],
        )

    # 1. Protect academic entities and numerical expressions with temporary placeholders
    placeholders: dict[str, str] = {}

    def _replace_academic(match: re.Match[str]) -> str:
        token = match.group(0)
        idx = len(placeholders)
        key = f"__ACADEMIC_ENT_{idx}__"
        placeholders[key] = token
        return key

    protected_text = _ACADEMIC_NUMBER_PROTECT_RE.sub(_replace_academic, text)

    # 2. Multi-word phrase pre-pass (e.g. "men ghir" -> "sans")
    phrase_placeholders: dict[str, tuple[str, str, str]] = {}
    has_arabizi = False
    detected_tokens: list[str] = []

    for phrase, (french_repl, arabic_repl) in MULTI_WORD_ARABIZI_LEXICON.items():
        pattern = re.compile(rf"\b{re.escape(phrase)}\b", re.IGNORECASE)
        for m in pattern.finditer(protected_text):
            has_arabizi = True
            matched_str = m.group(0)
            detected_tokens.append(matched_str)
            ph_key = f"__PHRASE_ENT_{len(phrase_placeholders)}__"
            phrase_placeholders[ph_key] = (french_repl, arabic_repl, matched_str)
        protected_text = pattern.sub(
            lambda m, pk=f"__PHRASE_ENT_{len(phrase_placeholders) - 1}__": pk,
            protected_text,
        )

    # 3. Tokenize and identify Arabizi words
    words = re.findall(r"[^\s.,!?;:()'\"]+|[.,!?;:()'\"]|\s+", protected_text)
    french_tokens: list[str] = []
    arabic_translit_tokens: list[str] = []

    for token in words:
        # Pass whitespace and punctuation through unchanged
        if not re.match(r"[A-Za-z0-9'_]+", token):
            french_tokens.append(token)
            arabic_translit_tokens.append(token)
            continue

        # Restore protected academic placeholders
        if token.startswith("__ACADEMIC_ENT_") and token in placeholders:
            real_val = placeholders[token]
            french_tokens.append(real_val)
            arabic_translit_tokens.append(real_val)
            continue

        # Restore multi-word phrase placeholders
        if token.startswith("__PHRASE_ENT_") and token in phrase_placeholders:
            french_repl, arabic_repl, _ = phrase_placeholders[token]
            french_tokens.append(french_repl)
            arabic_translit_tokens.append(arabic_repl)
            continue

        lower_token = token.lower()

        # 4. Check against Tunisian Arabizi dictionary
        if lower_token in ARABIZI_TO_FRENCH_LEXICON:
            has_arabizi = True
            detected_tokens.append(token)
            french_tokens.append(ARABIZI_TO_FRENCH_LEXICON[lower_token])
            arabic_translit_tokens.append(transliterate_phonetic_arabizi_word(token))
        # 5. Check for digit-based Arabizi words (e.g. 3aslema, n7eb, 9adech, nod5el)
        elif re.search(r"[23579]", lower_token) and re.search(r"[a-z]", lower_token):
            has_arabizi = True
            detected_tokens.append(token)
            translit = transliterate_phonetic_arabizi_word(token)
            arabic_translit_tokens.append(translit)
            french_tokens.append(ARABIZI_TO_FRENCH_LEXICON.get(lower_token, token))
        else:
            french_tokens.append(token)
            arabic_translit_tokens.append(token)

    normalized_french = "".join(french_tokens)
    normalized_french = re.sub(r"\s+", " ", normalized_french).strip()
    transliterated = "".join(arabic_translit_tokens)
    transliterated = re.sub(r"\s+", " ", transliterated).strip()

    # Re-insert any protected placeholders if still present
    for ph_key, real_val in placeholders.items():
        normalized_french = normalized_french.replace(ph_key, real_val)
        transliterated = transliterated.replace(ph_key, real_val)

    if has_arabizi:
        normalized_french = re.sub(
            r"\bcycle\s+ing\b", "cycle ingénieur", normalized_french, flags=re.IGNORECASE
        )
        normalized_french = re.sub(
            r"\bf\b(?=\s+(?:iit|isb|isa|sfax|tunis))",
            "à",
            normalized_french,
            flags=re.IGNORECASE,
        )

    return ArabiziNormalizationResult(
        original_text=text,
        is_arabizi=has_arabizi,
        normalized_french=normalized_french,
        transliterated_arabic=transliterated,
        detected_tokens=detected_tokens,
    )


# ---------------------------------------------------------------------------
# SA-96 / Bonus-S2-5: Bilingual Arabizi / Tunisian Derja RAG Query Expansion
# ---------------------------------------------------------------------------

DialectRegister = Literal["ARABIZI", "DERJA", "ARABIC", "FRENCH_OR_OTHER"]

# Strictly linguistic academic/admission dictionary mapping Tunisian Derja (Arabic script)
# and Arabizi tokens to canonical French RAG search phrases & keywords.
# Contains ZERO institutional facts, fees, thresholds, or deadlines.
DERJA_ARABIZI_RAG_ACADEMIC_MAP: dict[str, tuple[str, ...]] = {
    # Passerelle / transfer
    "باسرال": ("passerelle", "admission"),
    "باسريل": ("passerelle", "admission"),
    "جسور": ("passerelle", "admission"),
    "basrel": ("passerelle", "admission"),
    "passrel": ("passerelle", "admission"),
    # Cycle préparatoire
    "بريبا": ("cycle préparatoire", "préparatoire", "prépa"),
    "تحضيرية": ("cycle préparatoire", "préparatoire", "prépa"),
    "تحضيري": ("cycle préparatoire", "préparatoire", "prépa"),
    "briba": ("cycle préparatoire", "préparatoire", "prépa"),
    # Licence
    "إجازة": ("licence",),
    "اجازة": ("licence",),
    "ليسونس": ("licence",),
    "lisans": ("licence",),
    "lisance": ("licence",),
    "ijaza": ("licence",),
    # Master
    "ماستر": ("master",),
    "ماجستير": ("master",),
    # Relevé de notes / transcripts
    "رولفي": ("relevé de notes", "relevé", "notes"),
    "كشف": ("relevé de notes", "relevé", "notes"),
    "rolvi": ("relevé de notes", "relevé", "notes"),
    "roulvi": ("relevé de notes", "relevé", "notes"),
    # Frais de scolarité
    "معاليم": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    "مصاريف": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    "سوم": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    "فراي": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    "m3alim": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    "ma3alim": ("frais de scolarité", "frais", "scolarité", "tarifs"),
    # Conditions d'admission & inscription
    "شروط": ("conditions d'admission", "conditions", "admission", "accès"),
    "chrout": ("conditions d'admission", "conditions", "admission", "accès"),
    "chorout": ("conditions d'admission", "conditions", "admission", "accès"),
    "chourout": ("conditions d'admission", "conditions", "admission", "accès"),
    "قبول": ("admission", "éligibilité"),
    "9boul": ("admission", "éligibilité"),
    "9oboul": ("admission", "éligibilité"),
    "تسجيل": ("inscription", "préinscription", "admission"),
    "ترسيم": ("inscription", "préinscription", "admission"),
    "tasjil": ("inscription", "préinscription", "admission"),
    "tarsim": ("inscription", "préinscription", "admission"),
    # Bourses & moyenne
    "منحة": ("bourse", "bourses"),
    "منح": ("bourse", "bourses"),
    "بورس": ("bourse", "bourses"),
    "man7a": ("bourse", "bourses"),
    "manha": ("bourse", "bourses"),
    "معدل": ("moyenne", "notes"),
    "نوتات": ("notes", "moyenne"),
    "mo3adel": ("moyenne", "notes"),
    "mou3adel": ("moyenne", "notes"),
    # Orientation, études & filières
    "نقرا": ("formation", "filière", "études", "programme"),
    "قراية": ("formation", "filière", "études", "programme"),
    "ne9ra": ("formation", "filière", "études", "programme"),
    "na9ra": ("formation", "filière", "études", "programme"),
    "na9raw": ("formation", "filière", "études", "programme"),
    "9raya": ("formation", "filière", "études", "programme"),
    "تنصحني": ("orientation", "filière", "formation"),
    "نصحني": ("orientation", "filière", "formation"),
    "tensahni": ("orientation", "filière", "formation"),
    "tensa7ni": ("orientation", "filière", "formation"),
    "fech": ("filière", "formation", "orientation"),
    "fesh": ("filière", "formation", "orientation"),
    "شعبة": ("filière", "spécialité", "programme"),
    "شعب": ("filière", "spécialité", "programme"),
    "اختصاص": ("spécialité", "filière", "formation"),
    "اختصاصات": ("spécialité", "filière", "formation"),
    "تكوين": ("formation", "programme", "filière"),
    "تكوينات": ("formation", "programme", "filière"),
    "فيليار": ("filière", "spécialité", "formation"),
    "فيليارات": ("filière", "spécialité", "formation"),
    "ta5assos": ("spécialité", "filière", "formation"),
    "takhassos": ("spécialité", "filière", "formation"),
    "takwin": ("formation", "programme", "filière"),
    "cho3ba": ("filière", "spécialité", "programme"),
    # Ingénierie & spécialités
    "هندسة": ("cycle ingénieur", "ingénieur", "génie"),
    "مهندس": ("cycle ingénieur", "ingénieur", "génie"),
    "انجينيور": ("cycle ingénieur", "ingénieur", "génie"),
    "handasa": ("cycle ingénieur", "ingénieur", "génie"),
    "handassa": ("cycle ingénieur", "ingénieur", "génie"),
    "اعلامية": ("informatique", "génie logiciel"),
    "انفورماتيك": ("informatique", "génie logiciel"),
    "برمجة": ("génie logiciel", "développement", "informatique", "glid"),
    "i3lamiya": ("informatique", "génie logiciel"),
    "ذكاء": ("intelligence artificielle", "data science", "sdia"),
    "اصطناعي": ("intelligence artificielle", "data science", "sdia"),
    "داتا": ("data science", "sdia", "informatique"),
    "شبكات": ("réseaux", "sécurité", "arsi"),
    "سيبراني": ("cybersécurité", "sécurité", "arsi"),
    "عمارة": ("architecture", "ISA"),
    "معمارية": ("architecture", "ISA", "Cycle Architecture"),
    "ارشيتكتور": ("architecture", "ISA"),
    "archi": ("architecture", "ISA", "Cycle Architecture"),
    "amakhir": ("comparaison", "différence", "programmes"),
    "a7sen": ("comparaison", "différence", "programmes"),
    "ahsen": ("comparaison", "différence", "programmes"),
    "اماخير": ("comparaison", "différence", "programmes"),
    "تسيير": ("gestion", "management", "business"),
    "بيزنس": ("business", "management"),
    "مالية": ("finance",),
    "محاسبة": ("comptabilité",),
    "تسويق": ("marketing",),
    "باك": ("bac", "baccalauréat"),
    "بكالوريا": ("bac", "baccalauréat"),
    "افاق": ("débouchés", "métiers", "carrière"),
    "آفاق": ("débouchés", "métiers", "carrière"),
    "afa9": ("débouchés", "métiers", "carrière"),
    "afe9": ("débouchés", "métiers", "carrière"),
    "دبلوم": ("diplôme",),
    "شهادة": ("diplôme",),
}

_DERJA_ARABIC_CUES: frozenset[str] = frozenset(
    {
        "شنوة",
        "شنوما",
        "كيفاش",
        "قداش",
        "وين",
        "فما",
        "نحب",
        "تنجم",
        "باش",
        "متاع",
        "باسرال",
        "باسريل",
        "بريبا",
        "ليسونس",
        "رولفي",
        "معاليم",
        "سوم",
        "نوتات",
        "نقرا",
        "قراية",
        "تنصحني",
        "فيليار",
        "فيليارات",
        "بورس",
        "عسلامة",
    }
)

_ARABIC_CHAR_RE = re.compile(r"[\u0621-\u064A\u0671-\u06D3]")
_RAG_TOKEN_RE = re.compile(r"[A-Za-z0-9\u00C0-\u024F\u0621-\u064A\u0671-\u06D3+]+", re.UNICODE)
_ARABIC_PREFIXES: tuple[str, ...] = ("وال", "بال", "فال", "لل", "ال", "ب", "و", "ل")


_ACADEMIC_PHRASE_EXPANSIONS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(
            r"(?:الهندسة\s+الإعلامية|هندسة\s+إعلامية|g[ée]nie\s+info(?:rmatique)?|"
            r"\binfo\b(?=.*\b(?:nagra|na9ra|fili[èe]re|cycle|frais|iit|bac)\b)|"
            r"\b(?:nagra|na9ra|fili[èe]re|cycle|frais|iit)\b.*\binfo\b)",
            re.IGNORECASE,
        ),
        ("Cycle Ingénieur", "Génie Informatique", "GLID", "ARSI", "SDIA", "IIT"),
    ),
    (
        re.compile(r"(?:الهندسة\s+المعمارية|هندسة\s+معمارية|\barchi(?:tecture)?\b)", re.IGNORECASE),
        ("Architecture", "ISA", "Cycle Architecture"),
    ),
    (
        re.compile(r"(?:معاليم\s+الدراسة|مصاريف\s+الدراسة|سوم\s+القراية|فراي)", re.IGNORECASE),
        ("frais de scolarité", "tarifs", "inscription"),
    ),
    (
        re.compile(r"(?:بريبا|التحضيري)", re.IGNORECASE),
        ("Classes Préparatoires Intégrées", "Prépa", "IIT"),
    ),
    (
        re.compile(r"(?:شروط\s+القبول|معدل\s+القبول)", re.IGNORECASE),
        ("conditions", "admission", "prérequis", "moyenne"),
    ),
    (
        re.compile(r"(?:اماخير|amakhir|ama\s+ahsen|\ba7sen\b)", re.IGNORECASE),
        ("comparaison", "différence", "programmes"),
    ),
)


def _normalize_alef(token: str) -> str:
    return token.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")


def _lookup_dialect_rag_terms(token: str) -> tuple[str, ...] | None:
    """Resolve an Arabizi or Arabic/Derja token (handling Arabic prefixes) to French RAG terms."""
    lowered = token.lower()
    norm_ar = _normalize_alef(lowered)

    for candidate in (lowered, norm_ar):
        if candidate in DERJA_ARABIZI_RAG_ACADEMIC_MAP:
            return DERJA_ARABIZI_RAG_ACADEMIC_MAP[candidate]

    if _ARABIC_CHAR_RE.search(norm_ar):
        for prefix in _ARABIC_PREFIXES:
            if norm_ar.startswith(prefix) and len(norm_ar) - len(prefix) >= 3:
                stem = norm_ar[len(prefix) :]
                if stem in DERJA_ARABIZI_RAG_ACADEMIC_MAP:
                    return DERJA_ARABIZI_RAG_ACADEMIC_MAP[stem]
    return None


@dataclass(frozen=True)
class DialectQueryExpansion:
    """Bilingual pre-retrieval query expansion result for SA-96 (Bonus-S2-5)."""

    original_query: str
    detected_register: DialectRegister
    is_dialect_expanded: bool
    normalized_french: str
    canonical_french_terms: list[str] = field(default_factory=list)
    preserved_acronyms: list[str] = field(default_factory=list)
    expanded_bilingual_query: str = ""


def expand_dialect_query_for_rag(query: str) -> DialectQueryExpansion:
    """Expand Tunisian Arabizi & Derja queries into bilingual French+dialect RAG queries (SA-96).

    - Preserves original student dialect register verbatim in ``original_query`` for VISION's
      final response generation.
    - Maps Tunisian Derja and Arabizi academic terms (e.g. ``باسرال`` -> ``passerelle``,
      ``بريبا`` -> ``cycle préparatoire``, ``إجازة / ليسونس`` -> ``licence``,
      ``رولفي`` -> ``relevé de notes``, ``معاليم`` -> ``frais de scolarité``) into canonical
      French keywords for higher Recall@5 over French brochures in ``knowledge.chunks``.
    - Strictly preserves academic acronyms and figures (``IIT``, ``ISB``, ``ISA``, ``GLID``,
      ``SDIA``, ``ARSI``, ``L3``, ``Bac+3``).
    - Leaves pure French/English queries untouched to avoid query drift on non-dialect queries.
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return DialectQueryExpansion(
            original_query="",
            detected_register="FRENCH_OR_OTHER",
            is_dialect_expanded=False,
            normalized_french="",
            canonical_french_terms=[],
            preserved_acronyms=[],
            expanded_bilingual_query="",
        )

    # 1. Extract preserved academic acronyms & entities verbatim
    preserved_acronyms: list[str] = []
    seen_acronyms: set[str] = set()
    for m in _ACADEMIC_NUMBER_PROTECT_RE.finditer(cleaned):
        ent = m.group(0).strip()
        ent_key = ent.lower()
        if ent_key not in seen_acronyms:
            seen_acronyms.add(ent_key)
            preserved_acronyms.append(ent)

    # 2. Run Arabizi normalizer & phrase-level academic expansions
    arabizi_res = normalize_arabizi_to_french(cleaned)
    has_arabic_script = bool(_ARABIC_CHAR_RE.search(cleaned))

    raw_tokens = _RAG_TOKEN_RE.findall(cleaned)
    has_derja_arabic = False
    canonical_terms: list[str] = []
    seen_canonical: set[str] = set()

    for phrase_re, phrase_terms in _ACADEMIC_PHRASE_EXPANSIONS:
        if phrase_re.search(cleaned):
            for fr_term in phrase_terms:
                key = fr_term.lower()
                if key not in seen_canonical:
                    seen_canonical.add(key)
                    canonical_terms.append(fr_term)

    for tok in raw_tokens:
        norm_tok = _normalize_alef(tok.lower())
        if norm_tok in _DERJA_ARABIC_CUES:
            has_derja_arabic = True
        elif has_arabic_script:
            for prefix in _ARABIC_PREFIXES:
                if norm_tok.startswith(prefix) and norm_tok[len(prefix) :] in _DERJA_ARABIC_CUES:
                    has_derja_arabic = True
                    break

        mapped = _lookup_dialect_rag_terms(tok)
        if mapped:
            for fr_term in mapped:
                key = fr_term.lower()
                if key not in seen_canonical:
                    seen_canonical.add(key)
                    canonical_terms.append(fr_term)

    # 3. Determine dialect register (original student register preserved for VISION)
    if arabizi_res.is_arabizi:
        detected_register: DialectRegister = "ARABIZI"
    elif has_derja_arabic:
        detected_register = "DERJA"
    elif has_arabic_script:
        detected_register = "ARABIC"
    else:
        detected_register = "FRENCH_OR_OTHER"

    # 4. Build normalized French & bilingual expanded query
    normalized_french = arabizi_res.normalized_french if arabizi_res.is_arabizi else cleaned
    is_dialect = detected_register in ("ARABIZI", "DERJA", "ARABIC")
    is_dialect_expanded = bool(is_dialect and (arabizi_res.is_arabizi or canonical_terms))

    if not is_dialect_expanded:
        expanded_bilingual = cleaned
    else:
        parts: list[str] = []
        # Normalized structured French translation first for French-corpus alignment
        if normalized_french:
            parts.append(normalized_french)
        # Canonical French academic keywords not already present in normalized_french
        norm_lower = normalized_french.lower()
        extra_canonical = [t for t in canonical_terms if t.lower() not in norm_lower]
        if extra_canonical:
            parts.append(" ".join(extra_canonical))
        # Ensure preserved academic acronyms remain explicitly anchored
        combined_so_far = " ".join(parts).lower()
        missing_acronyms = [a for a in preserved_acronyms if a.lower() not in combined_so_far]
        if missing_acronyms:
            parts.append(" ".join(missing_acronyms))
        # Append original raw dialect query for bilingual dense matching (bge-m3)
        if cleaned.lower() != normalized_french.lower():
            parts.append(cleaned)
        expanded_bilingual = re.sub(r"\s+", " ", " ".join(parts)).strip()

    return DialectQueryExpansion(
        original_query=cleaned,
        detected_register=detected_register,
        is_dialect_expanded=is_dialect_expanded,
        normalized_french=normalized_french,
        canonical_french_terms=canonical_terms,
        preserved_acronyms=preserved_acronyms,
        expanded_bilingual_query=expanded_bilingual,
    )
