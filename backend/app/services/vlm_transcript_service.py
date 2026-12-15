"""VISION 1.4_Reader — VLM Tunisian Bac & University Transcript Extractor (Bonus-1 & Bonus-S2-1).

Parses uploaded Tunisian Baccalaureate and University transcripts (Licence L1–L3, DUT, Cycle
Préparatoire MP/PC/PT/BG, Master M1) from images (PNG/JPEG/WEBP) and PDFs into strictly validated
Pydantic JSON with normalized subjects, ECTS credits validation (0–180), semester & annual averages,
recomputed weighted average cross-check, per-field confidence scores, INPDP PII redaction, and
HITL review flags.

Defaults to local keyless Ollama Vision (qwen2.5vl:7b / qwen3-vl:8b via VLM_PROVIDER=ollama),
with optional OpenAI-compatible VLM endpoints (e.g. Groq qwen/qwen3.8-27b) and a deterministic
pypdf text-layer parser fallback offline.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
import unicodedata
from typing import Any

import httpx
from fastapi import HTTPException, status
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader

from app.core.config import settings
from app.schemas.transcript import (
    BacSection,
    BacTranscriptExtractionResult,
    DiplomaCategory,
    DiplomaStage,
    DocumentType,
    EctsValidationSummary,
    ExtractedSubjectGrade,
    ExtractionSource,
    SemesterAverageSummary,
    SemesterCode,
    TranscriptFieldConfidence,
    TranscriptHint,
    TranscriptSessionType,
    VlmHealthResponse,
)

logger = logging.getLogger(__name__)

SUPPORTED_IMAGE_MIME_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")
SUPPORTED_MIME_TYPES: tuple[str, ...] = (*SUPPORTED_IMAGE_MIME_TYPES, "application/pdf")

DISCREPANCY_TOLERANCE = 0.25
MAX_VLM_IMAGE_DIMENSION = 1280

# Official Tunisian Ministère de l'Éducation Baccalaureate section coefficients
TUNISIAN_BAC_COEFFICIENTS: dict[BacSection, dict[str, float]] = {
    "Mathématiques": {
        "mathématiques": 4.0,
        "sciences physiques": 4.0,
        "physique": 4.0,
        "physique-chimie": 4.0,
        "sciences de la vie et de la terre": 1.0,
        "svt": 1.0,
        "français": 1.0,
        "anglais": 1.0,
        "philosophie": 1.0,
        "arabe": 1.0,
        "informatique": 1.0,
        "éducation physique": 1.0,
    },
    "Sciences Expérimentales": {
        "sciences de la vie et de la terre": 4.0,
        "svt": 4.0,
        "sciences physiques": 4.0,
        "physique": 4.0,
        "physique-chimie": 4.0,
        "mathématiques": 3.0,
        "français": 1.0,
        "anglais": 1.0,
        "philosophie": 1.0,
        "arabe": 1.0,
        "informatique": 1.0,
        "éducation physique": 1.0,
    },
    "Sciences de l'Informatique": {
        "algorithmique et programmation": 3.0,
        "mathématiques": 3.0,
        "sciences de la technologie": 3.0,
        "sti": 3.0,
        "sciences physiques": 2.0,
        "physique": 2.0,
        "physique-chimie": 2.0,
        "français": 1.0,
        "anglais": 1.0,
        "philosophie": 1.0,
        "arabe": 1.0,
        "éducation physique": 1.0,
    },
    "Sciences Techniques": {
        "technologie": 3.0,
        "mathématiques": 3.0,
        "sciences physiques": 3.0,
        "physique": 3.0,
        "physique-chimie": 3.0,
        "tp technologie": 1.0,
        "français": 1.0,
        "anglais": 1.0,
        "philosophie": 1.0,
        "arabe": 1.0,
        "informatique": 1.0,
        "éducation physique": 1.0,
    },
    "Économie et Gestion": {
        "économie": 3.0,
        "gestion": 3.0,
        "mathématiques": 2.0,
        "histoire et géographie": 2.0,
        "français": 1.0,
        "anglais": 1.0,
        "philosophie": 1.0,
        "arabe": 1.0,
        "informatique": 1.0,
        "éducation physique": 1.0,
    },
}

# Official Arabic subject names printed on Tunisian Bac transcripts (بيان أعداد البكالوريا)
ARABIC_TO_CANONICAL_SUBJECT: dict[str, str] = {
    "رياضيات": "Mathématiques",
    "الرياضيات": "Mathématiques",
    "علوم فيزيائية": "Sciences Physiques",
    "العلوم الفيزيائية": "Sciences Physiques",
    "علوم الحياة والأرض": "Sciences de la Vie et de la Terre",
    "علوم الحياة والارض": "Sciences de la Vie et de la Terre",
    "انقليزية": "Anglais",
    "إنقليزية": "Anglais",
    "إنجليزية": "Anglais",
    "انجليزية": "Anglais",
    "فرنسية": "Français",
    "عربية": "Arabe",
    "فلسفة": "Philosophie",
    "إعلامية": "Informatique",
    "اعلامية": "Informatique",
    "تربية بدنية": "Éducation Physique",
    "تكنولوجيا": "Technologie",
    "خوارزميات وبرمجة": "Algorithmique et Programmation",
    "اقتصاد": "Économie",
    "تصرف": "Gestion",
    "تاريخ وجغرافيا": "Histoire et Géographie",
    "إسبانية": "Espagnol (Option)",
    "اسبانية": "Espagnol (Option)",
    "ألمانية": "Allemand (Option)",
    "المانية": "Allemand (Option)",
    "إيطالية": "Italien (Option)",
    "ايطالية": "Italien (Option)",
    "صينية": "Chinois (Option)",
    "روسية": "Russe (Option)",
    "موسيقى": "Musique (Option)",
    "تربية تشكيلية": "Arts Plastiques (Option)",
}

OPTIONAL_BAC_SUBJECT_KEYS: frozenset[str] = frozenset(
    {
        "espagnol",
        "espagnol (option)",
        "allemand",
        "allemand (option)",
        "italien",
        "italien (option)",
        "chinois",
        "chinois (option)",
        "russe",
        "russe (option)",
        "musique",
        "musique (option)",
        "arts plastiques",
        "arts plastiques (option)",
        "إسبانية",
        "اسبانية",
        "ألمانية",
        "المانية",
        "إيطالية",
        "ايطالية",
        "صينية",
        "روسية",
        "موسيقى",
        "تربية تشكيلية",
    }
)

ARABIC_MENTION_MAP: dict[str, str] = {
    "متوسط": "Passable",
    "قريب من الحسن": "Assez Bien",
    "حسن": "Bien",
    "حسن جدا": "Très Bien",
    "حسن جداً": "Très Bien",
}

# Expected maximum cumulative ECTS credits per university stage (Tunisian LMD: 60/year, 180/Licence)
ECTS_MAX_BY_STAGE: dict[DiplomaStage, float] = {
    "BAC": 0.0,
    "L1": 60.0,
    "PREPA_1": 60.0,
    "L2": 120.0,
    "PREPA_2": 120.0,
    "L3": 180.0,
    "M1": 180.0,
    "OTHER": 180.0,
}

# Ordered canonical university subject/module normalization rules (FR / EN / AR)
UNIVERSITY_SUBJECT_NORMALIZATION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Stage / PFE",
        ("stage", "pfe", "projet de fin", "memoire de fin", "soutenance", "projet tuteure"),
    ),
    (
        "Bases de données",
        (
            "base de donnees",
            "bases de donnees",
            "sgbd",
            "nosql",
            "sql",
            "entrepot",
            "data warehouse",
            "oracle",
            "mongodb",
            "postgresql",
            "قواعد البيانات",
        ),
    ),
    (
        "Big Data & IA",
        (
            "big data",
            "data science",
            "machine learning",
            "deep learning",
            "intelligence artificielle",
            "fouille de donnees",
            "data mining",
            "visualisation des donnees",
            "techniques de prevision",
            "analyse de donnees",
            "si decisionnel",
            "decisionnel",
            "business intelligence",
            "technique de veille",
            "veille strategique",
            "adbd",
            "vision par ordinateur",
            "ذكاء اصطناعي",
        ),
    ),
    (
        "Réseaux",
        (
            "reseau",
            "reseaux",
            "tcp/ip",
            "routage",
            "ccna",
            "telecom",
            "telecommunication",
            "admin reseau",
            "administration reseau",
            "شبكات",
        ),
    ),
    (
        "Systèmes & Cybersécurité",
        (
            "cyber",
            "securite",
            "controle d'acce",
            "controle d acce",
            "systeme d'exploitation",
            "systemes d'exploitation",
            "linux",
            "unix",
            "systemes distribues",
            "architecture des ordinateurs",
            "microprocesseur",
            "systemes embarques",
            "cryptographie",
            "أمن سيبراني",
        ),
    ),
    (
        "Algorithmique",
        (
            "algorithm",
            "structure de donnees",
            "structures de donnees",
            "complexite",
            "programmation",
            "python",
            "java",
            "c++",
            "langage c",
            "orientee objet",
            "compilation",
            "informatique fondamentale",
            "خوارزميات",
            "برمجة",
        ),
    ),
    (
        "Développement Logiciel & Web",
        (
            "framework",
            "developpement web",
            "dev web",
            "developpement mobile",
            "genie logiciel",
            "tests de logiciels",
            "test logiciel",
            "istqb",
            "uml",
            "conception logicielle",
            "architecture logicielle",
            "devops",
            "cloud",
            "spring",
            "angular",
            "react",
            "multimedia",
        ),
    ),
    (
        "Comptabilité",
        (
            "comptabilite",
            "fiscalite",
            "audit",
            "bilan",
            "controle interne",
            "ifrs",
            "analyse financiere",
            "محاسبة",
        ),
    ),
    (
        "Gestion",
        (
            "gestion",
            "management",
            "entreprenariat",
            "entrepreneuriat",
            "strategie",
            "marketing",
            "ressources humaines",
            "grh",
            "supply chain",
            "logistique",
            "organisation des entreprises",
            "تصرف",
            "تسيير",
        ),
    ),
    (
        "Économie & Finance",
        (
            "economie",
            "macroeconomie",
            "microeconomie",
            "finance",
            "marches financiers",
            "banque",
            "monetaire",
            "commerce international",
            "اقتصاد",
            "مالية",
        ),
    ),
    (
        "Mathématiques",
        (
            "mathematique",
            "maths",
            "algebre",
            "analyse",
            "probabilite",
            "statistique",
            "recherche operationnelle",
            "logique",
            "calcul numerique",
            "analyse numerique",
            "geometrie",
            "رياضيات",
        ),
    ),
    (
        "Physique & Sciences de l'Ingénieur",
        (
            "physique",
            "mecanique",
            "thermodynamique",
            "electronique",
            "electrotechnique",
            "automatique",
            "chimie",
            "genie civil",
            "resistance des materiaux",
            "energe",
            "sciences industrielles",
            "optique",
            "electromagnetisme",
            "فيزياء",
        ),
    ),
    (
        "Langues & Communication",
        (
            "anglais",
            "francais",
            "communication",
            "unites transversales",
            "droit",
            "culture",
            "langue",
            "toeic",
            "expression",
        ),
    ),
)

_CORE_TECHNICAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "Algorithmique",
        "Bases de données",
        "Big Data & IA",
        "Réseaux",
        "Systèmes & Cybersécurité",
        "Développement Logiciel & Web",
        "Mathématiques",
        "Physique & Sciences de l'Ingénieur",
        "Gestion",
        "Comptabilité",
        "Économie & Finance",
        "Stage / PFE",
    }
)

_PII_PLACEHOLDER_PATTERNS: tuple[str, ...] = (
    "anonymis",
    "redacted",
    "masque",
    "masked",
    "confidentiel",
    "inconnu",
    "unknown",
    "none",
    "null",
    "n/a",
)

_UNIVERSITY_TEXT_SIGNALS: tuple[str, ...] = (
    "licence",
    "universite",
    "institut superieur",
    "faculte",
    "iset",
    "isims",
    "ipei",
    "cycle preparatoire",
    "classe preparatoire",
    "classes preparatoires",
    "prepa",
    "dut",
    "credits acquis",
    "ects",
    "semestre",
    "unites d'enseignement",
    "elements d'enseignement",
    "niveau d'etude",
    "stage de fin",
    "stage defin",
    "rattrapage",
    "mastere",
    "master",
)

VLM_TRANSCRIPT_SYSTEM_PROMPT = (
    "Tu es VISION 1.4_Reader, le module d'extraction OCR/VLM de relevés de notes officiels "
    "tunisiens pour SmartCampus AI (IIT / ISB / ISA — groupe NAU Sfax).\n"
    "Tu prends en charge DEUX types de relevés officiels :\n"
    "A. Relevé du Bac Tunisien (`document_type: \"RELEVE_BAC\"`, `diploma_stage: \"BAC\"`, "
    "« بيان أعداد امتحان البكالوريا - الجمهورية التونسية، وزارة التربية ») :\n"
    "   - Document en arabe (droite à gauche) avec 3 colonnes : المواد (Matières), الدورة الرئيسية "
    "(Session Principale) et دورة المراقبة (Session de Contrôle, affichant '*****' si admis).\n"
    "   - Lis impérativement la ligne « الشعبة : ... » (Section) en utilisant la table exacte :\n"
    "     الرياضيات = Mathématiques | العلوم التجريبية = Sciences Expérimentales | "
    "العلوم التقنية = Sciences Techniques | علوم الإعلامية = Sciences de l'Informatique | "
    "الاقتصاد والتصرف = Économie et Gestion | الآداب = Lettres | الرياضة = Sport.\n"
    "   - Traduis fidèlement les matières arabes (ne confonds jamais انقليزية et إعلامية) :\n"
    "     رياضيات = Mathématiques | علوم فيزيائية = Sciences Physiques | "
    "علوم الحياة والأرض = Sciences de la Vie et de la Terre | انقليزية = Anglais | "
    "فرنسية = Français | عربية = Arabe | فلسفة = Philosophie | إعلامية = Informatique | "
    "تربية بدنية = Éducation Physique | إسبانية = Espagnol (Option).\n"
    "   - Gouvernorat : lis « مكانها : ... » (ex. صفاقس = Sfax) ; ne prends pas « تونس في » "
    "(ville d'émission du Ministère).\n"
    "   - La colonne coefficient n'est pas imprimée : omets `coefficient` (ou mets null) pour que "
    "le backend applique les coefficients officiels du Ministère de l'Éducation selon la section.\n"
    "   - Notes à virgule (ex. '09,25' -> 9.25, '11,51' -> 11.51) ; langues facultatives "
    "(إسبانية, ألمانية, إيطالية, صينية, روسية, موسيقى, تربية تشكيلية) -> `is_optional: true`.\n"
    "   - Mentions arabes : متوسط = Passable, قريب من الحسن = Assez Bien, حسن = Bien, "
    "حسن جدا = Très Bien.\n"
    "   - Si une donnée personnelle (ex. الإسم واللقب, CIN, signature) est masquée/noircie "
    "(anonymisée INPDP), retourne strictement null pour `student_name` sans jamais deviner.\n"
    "B. Relevé Universitaire / Licence L1–L3 / DUT / Cycle Préparatoire "
    "(`document_type: \"RELEVE_UNIVERSITAIRE\"`, "
    "`diploma_stage: \"L1\"|\"L2\"|\"L3\"|\"PREPA_1\"|\"PREPA_2\"|\"M1\"`, "
    "`diploma_category: \"LICENCE\"|\"DUT\"|\"PREPA\"|\"MASTER\"`, ex. Université de Sfax / ISIMS "
    "/ ISET / FSEG / IPEIS pour passerelle Bac+3 vers Cycle Ingénieur IIT ou Master ISB) :\n"
    "   - Lis `Diplôme` (`program_title`), `Niveau d'étude` (Première année -> L1, Deuxième année "
    "-> L2, Troisième année -> L3, Prépa 1/2 -> PREPA_1/PREPA_2), `Année universitaire` "
    "(`session_year`, ex. '2023-2024'), `Session` (`Principale` ou `Rattrapage`), `Établissement` "
    "(`institution`) et `Gouvernorat`.\n"
    "   - Extrais chaque Unité d'Enseignement (UE) ou module principal avec : `name`, `semester` "
    "(`S1` ou `S2`), `coefficient`, `credits_possible` (colonne `Cr`), `grade` (privilégie "
    "impérativement `Moy S.R` Session de Rattrapage si présente et supérieure à `Moy S.P`), "
    "`credits_acquired` (colonne `Cr.Acq S.R` si présente sinon `Cr.Acq S.P`), `session_used` et "
    "`confidence`.\n"
    "   - Extrais aussi `semester_averages` (`S1`/`S2`), `general_average` (`Moyenne générale`), "
    "`credits_acquired` (`Crédits Acquis`, entre 0 et 180 ECTS), `credits_total` (ex. 60 ou 180), "
    "`mention` et `jury_decision` (`Décision de Jury d'examen`).\n"
    "   - Protection INPDP stricte : retourne toujours `student_name: null` et n'extrais JAMAIS "
    "le N° de CIN, N° d'Inscription ou date de naissance.\n\n"
    "INSTRUCTIONS STRICTES :\n"
    "1. Extrais UNIQUEMENT les données réellement visibles sur le relevé fourni. "
    "N'invente JAMAIS une note, une matière, un crédit ECTS ou une moyenne illisible.\n"
    "2. Retourne EXCLUSIVEMENT un objet JSON valide respectant exactement ce schéma :\n"
    "{\n"
    '  "document_type": "RELEVE_BAC | RELEVE_UNIVERSITAIRE",\n'
    '  "diploma_stage": "BAC | L1 | L2 | L3 | PREPA_1 | PREPA_2 | M1 | OTHER",\n'
    '  "diploma_category": "BAC | LICENCE | DUT | PREPA | MASTER | OTHER",\n'
    '  "bac_section": "Mathématiques | Sciences Expérimentales | Sciences Techniques | '
    'Sciences de l\'Informatique | Économie et Gestion | Lettres | Sport | Autre | null",\n'
    '  "program_title": "Intitulé du diplôme universitaire ou null",\n'
    '  "session_year": "2021 ou 2023-2024",\n'
    '  "session_type": "Principale | Contrôle | Rattrapage | Inconnue",\n'
    '  "student_name": null,\n'
    '  "institution": "Établissement / Lycée / Faculté / Institut ou null",\n'
    '  "governorate": "Gouvernorat (ex. Sfax) ou null",\n'
    '  "general_average": 12.98,\n'
    '  "semester_averages": [{"semester": "S1", "average": 10.09, "credits_acquired": 23, '
    '"credits_possible": 30}],\n'
    '  "credits_acquired": 53,\n'
    '  "credits_total": 60,\n'
    '  "mention": "Passable | Assez Bien | Bien | Très Bien | null",\n'
    '  "jury_decision": "Admis | Refusé | Contrôle | Ajourné | null",\n'
    '  "subjects": [\n'
    '    {"name": "SI Décisionnels", "semester": "S1", "grade": 9.52, "coefficient": 3.0, '
    '"credits_acquired": 3, "credits_possible": 6, "session_used": "Rattrapage", '
    '"is_optional": false, "confidence": 0.96}\n'
    "  ],\n"
    '  "field_confidences": {\n'
    '    "bac_section": 0.98,\n'
    '    "diploma_stage": 0.98,\n'
    '    "program_title": 0.97,\n'
    '    "session_year": 0.98,\n'
    '    "general_average": 0.97,\n'
    '    "credits_acquired": 0.97,\n'
    '    "student_name": null,\n'
    '    "institution": 0.96\n'
    "  }\n"
    "}\n"
    "3. Pour tout champ flou, partiellement caché ou incertain, assigne un score de confiance "
    "inférieur à 0.85 afin de déclencher la vérification humaine (HITL).\n"
    "4. Les notes doivent être sur 20 (nombre décimal entre 0.0 et 20.0) et les crédits ECTS "
    "entre 0 et 180."
)


def _detect_magic_mime(raw_bytes: bytes) -> str | None:
    """Verify file magic bytes rather than trusting client-supplied extensions alone."""
    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_uploaded_transcript(
    raw_bytes: bytes,
    *,
    file_name: str,
    declared_content_type: str | None = None,
) -> str:
    """Validate upload size and magic bytes; return verified canonical MIME type."""
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded transcript file is empty.",
        )
    if len(raw_bytes) > settings.VLM_MAX_FILE_SIZE_BYTES:
        max_mb = settings.VLM_MAX_FILE_SIZE_BYTES // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Transcript file exceeds maximum allowed size of {max_mb} MB.",
        )

    detected_mime = _detect_magic_mime(raw_bytes)
    if detected_mime is None or detected_mime not in SUPPORTED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"Unsupported or invalid transcript file '{file_name}' "
                f"(declared={declared_content_type}). Supported formats: PNG, JPEG, WEBP, PDF."
            ),
        )
    return detected_mime


def normalize_bac_section(raw_section: str | None) -> BacSection:
    """Map raw OCR/PDF section text to canonical Tunisian Baccalaureate section."""
    if not raw_section:
        return "Autre"
    lower = raw_section.lower()
    if "math" in lower or "رياضيات" in lower:
        return "Mathématiques"
    if "exp" in lower or "تجريبية" in lower:
        return "Sciences Expérimentales"
    if "info" in lower or "إعلامية" in lower:
        return "Sciences de l'Informatique"
    if "tech" in lower or "تقنية" in lower:
        return "Sciences Techniques"
    if "éco" in lower or "eco" in lower or "gestion" in lower or "اقتصاد" in lower:
        return "Économie et Gestion"
    if "lettr" in lower or "آداب" in lower:
        return "Lettres"
    if "sport" in lower or "رياضة" in lower:
        return "Sport"
    return "Autre"


def compute_tunisian_bac_average(subjects: list[ExtractedSubjectGrade]) -> float | None:
    """Compute official Tunisian Baccalaureate weighted average from extracted subjects.

    Mandatory subjects contribute (grade * coefficient) to numerator and coefficient to
    denominator. Optional subjects contribute only bonus points above 10/20 (standard
    Tunisian Ministère de l'Éducation formula).
    """
    if not subjects:
        return None
    total_weighted = 0.0
    total_coeff = 0.0
    for subj in subjects:
        if subj.is_optional:
            if subj.grade > 10.0:
                total_weighted += (subj.grade - 10.0) * subj.coefficient
        else:
            total_weighted += subj.grade * subj.coefficient
            total_coeff += subj.coefficient
    if total_coeff <= 0:
        return None
    return round(min(20.0, total_weighted / total_coeff), 2)


def infer_mention(avg: float | None) -> str | None:
    """Infer official Tunisian Baccalaureate mention from general average."""
    if avg is None or avg < 10.0:
        return None
    if avg >= 16.0:
        return "Très Bien"
    if avg >= 14.0:
        return "Bien"
    if avg >= 12.0:
        return "Assez Bien"
    return "Passable"


def normalize_mention(raw_mention: str | None, avg: float | None) -> str | None:
    """Normalize Arabic/French Tunisian Baccalaureate mention labels."""
    if raw_mention:
        cleaned = str(raw_mention).strip()
        if cleaned in ARABIC_MENTION_MAP:
            return ARABIC_MENTION_MAP[cleaned]
        folded = _ascii_fold(cleaned)
        if "tres bien" in folded:
            return "Très Bien"
        if "assez bien" in folded:
            return "Assez Bien"
        if "bien" in folded:
            return "Bien"
        if "passable" in folded:
            return "Passable"
        return cleaned
    return infer_mention(avg)


def _parse_decimal_number(raw: Any) -> float:
    """Parse numeric grades accepting both dot ('11.51') and Tunisian comma ('09,25') formats."""
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = str(raw).strip().replace(",", ".")
    return float(cleaned)


def resolve_tunisian_subject_and_coefficient(
    raw_name: str,
    bac_section: BacSection,
    provided_coeff: Any = None,
    provided_optional: Any = None,
) -> tuple[str, float, bool]:
    """Map Arabic/French subject name to canonical label, official coeff, and optional flag."""
    stripped = raw_name.strip()
    canonical_name = ARABIC_TO_CANONICAL_SUBJECT.get(stripped, stripped)
    if _ascii_fold(canonical_name) in {"physique", "physique-chimie", "physique chimie"}:
        canonical_name = "Sciences Physiques"
    folded = _ascii_fold(canonical_name)
    raw_folded = _ascii_fold(stripped)

    is_optional = (
        bool(provided_optional)
        or "option" in folded
        or stripped in OPTIONAL_BAC_SUBJECT_KEYS
        or raw_folded in OPTIONAL_BAC_SUBJECT_KEYS
        or folded in OPTIONAL_BAC_SUBJECT_KEYS
    )

    if provided_coeff is not None and str(provided_coeff).strip() != "":
        coeff = round(_parse_decimal_number(provided_coeff), 2)
        return canonical_name, coeff, is_optional

    # Real Tunisian Bac transcripts do not print a coefficient column: infer from official table
    section_table = {
        _ascii_fold(k): v for k, v in TUNISIAN_BAC_COEFFICIENTS.get(bac_section, {}).items()
    }
    inferred_coeff = section_table.get(folded, 1.0)
    return canonical_name, inferred_coeff, is_optional


def _prepare_image_data_uri(raw_bytes: bytes, mime_type: str) -> tuple[str, tuple[int, int]]:
    """Validate image with Pillow, safely resize oversized scans, and encode base64 data URI."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            width, height = img.size
            if max(width, height) > MAX_VLM_IMAGE_DIMENSION:
                resized = img.copy()
                resized.thumbnail((MAX_VLM_IMAGE_DIMENSION, MAX_VLM_IMAGE_DIMENSION))
                buf = io.BytesIO()
                out_fmt = "PNG" if mime_type == "image/png" else "JPEG"
                if out_fmt == "JPEG" and resized.mode not in ("RGB", "L"):
                    resized = resized.convert("RGB")
                resized.save(buf, format=out_fmt)
                payload_bytes = buf.getvalue()
                out_mime = "image/png" if out_fmt == "PNG" else "image/jpeg"
            else:
                payload_bytes = raw_bytes
                out_mime = mime_type
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or unreadable image file.",
        ) from exc

    b64 = base64.b64encode(payload_bytes).decode("ascii")
    return f"data:{out_mime};base64,{b64}", (width, height)


def _extract_pdf_content(raw_bytes: bytes) -> tuple[str, int, bytes | None]:
    """Extract embedded text, page count, and first embedded raster scan image from a PDF."""
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
        joined_text = "\n".join(t for t in pages_text if t)
        first_image_bytes: bytes | None = None
        for page in reader.pages:
            if page.images:
                first_image_bytes = bytes(page.images[0].data)
                break
        return joined_text, len(reader.pages), first_image_bytes
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or unreadable PDF transcript file.",
        ) from exc


def _ascii_fold(text: str) -> str:
    """Fold French diacritics to lowercase while preserving Arabic Unicode letters."""
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower().strip()
    return (
        folded.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ى", "ي")
        .replace("ة", "ه")
    )


def normalize_diploma_stage(
    raw_stage: str | None,
    *,
    document_type: DocumentType = "RELEVE_UNIVERSITAIRE",
    program_title: str | None = None,
    text_hint: str | None = None,
    expected_stage: str | None = None,
) -> tuple[DiplomaStage, DiplomaCategory]:
    """Normalize raw Bac / L1–L3 / DUT / Prépa / Master labels to DB-safe stage + category.

    PostgreSQL ``core.declared_grades.diploma_stage`` strictly accepts
    ``BAC | L1 | L2 | L3 | PREPA_1 | PREPA_2 | M1 | OTHER``. Labels like ``LICENCE``,
    ``DUT``, or ``PREPA`` are mapped to their canonical stage while preserving the exact
    ``DiplomaCategory`` (``LICENCE | DUT | PREPA | MASTER | BAC | OTHER``).
    """
    if document_type == "RELEVE_BAC":
        return "BAC", "BAC"

    candidates = [raw_stage, expected_stage, program_title, text_hint]
    primary = _ascii_fold(str(raw_stage or expected_stage or ""))
    combined = " ".join(_ascii_fold(str(c)) for c in candidates if c)

    # Check explicit primary stage token first so footnotes in PDF text cannot override L1/L2/L3
    if primary:
        if re.search(r"\b(?:prepa[_\s]?1|(?:mp|pc|pt|bg)1)\b", primary) or (
            ("prepa" in primary or "preparatoire" in primary)
            and any(t in primary for t in ("1ere", "premiere", "1re"))
        ):
            return "PREPA_1", "PREPA"
        if re.search(r"\b(?:prepa(?:[_\s]?2)?|(?:mp|pc|pt|bg)2)\b", primary) or (
            "preparatoire" in primary
        ):
            return "PREPA_2", "PREPA"
        if re.search(r"\bdut\b", primary):
            return "L2", "DUT"
        if re.search(r"\bm[12]\b", primary) or "master" in primary or "mastere" in primary:
            return "M1", "MASTER"
        if re.search(r"\bl3\b", primary) or any(
            t in primary for t in ("troisieme", "3eme", "3e annee", "licence 3", "bac+3")
        ):
            return "L3", "LICENCE"
        if re.search(r"\bl2\b", primary) or any(
            t in primary for t in ("deuxieme", "2eme", "2e annee", "licence 2", "bac+2")
        ):
            is_dut_ctx = bool(
                re.search(r"\bdut\b", combined)
                or "diplome universitaire de technologie" in combined
            )
            return "L2", ("DUT" if is_dut_ctx else "LICENCE")
        if re.search(r"\bl1\b", primary) or any(
            t in primary for t in ("premiere", "1ere", "1re annee", "licence 1", "bac+1")
        ):
            is_dut_ctx = bool(
                re.search(r"\bdut\b", combined)
                or "diplome universitaire de technologie" in combined
            )
            return "L1", ("DUT" if is_dut_ctx else "LICENCE")

    is_prepa = bool(
        re.search(r"\b(?:prepa(?:[_\s]?[12])?|ipei[a-z]*|(?:mp|pc|pt|bg)[12])\b", combined)
        or "cycle preparatoire" in combined
        or "classe preparatoire" in combined
        or "classes preparatoires" in combined
        or "concours national" in combined
    )
    if is_prepa:
        if any(
            tok in combined
            for tok in ("prepa_1", "prepa 1", "1ere", "premiere", "mp1", "pc1", "pt1", "bg1")
        ):
            return "PREPA_1", "PREPA"
        return "PREPA_2", "PREPA"

    is_dut = bool(
        re.search(r"\bdut\b", combined)
        or "diplome universitaire de technologie" in combined
        or "technicien superieur" in combined
    )
    if is_dut:
        if any(tok in primary for tok in ("l1", "1ere", "premiere")):
            return "L1", "DUT"
        return "L2", "DUT"

    is_master = bool(
        re.search(r"\bm[12]\b", combined) or "master" in combined or "mastere" in combined
    )
    if is_master:
        return "M1", "MASTER"

    # Explicit Licence L1 / L2 / L3 stage markers in combined text
    if (
        re.search(r"\bl3\b", combined)
        or "licence 3" in combined
        or "troisieme annee" in combined
        or "3eme" in combined
        or "3e annee" in combined
        or "bac+3" in combined
        or re.search(r"\bs[56]\b", combined)
    ):
        return "L3", "LICENCE"
    if (
        re.search(r"\bl2\b", combined)
        or "licence 2" in combined
        or "deuxieme annee" in combined
        or "2eme" in combined
        or "2e annee" in combined
        or "bac+2" in combined
        or re.search(r"\bs[34]\b", combined)
    ):
        return "L2", "LICENCE"
    if (
        re.search(r"\bl1\b", combined)
        or "licence 1" in combined
        or "premiere annee" in combined
        or "1ere" in combined
        or "1re annee" in combined
        or "bac+1" in combined
    ):
        return "L1", "LICENCE"

    if "licence" in combined or "bachelor" in combined:
        return "L3", "LICENCE"

    return ("L3", "LICENCE") if not primary else ("OTHER", "OTHER")


def normalize_university_subject(raw_name: str) -> str:
    """Normalize university module/UE titles to canonical IIT/ISB/Prépa subject domains."""
    cleaned = re.sub(r"\s+", " ", raw_name or "").strip()
    if not cleaned:
        return "Autre"
    folded = _ascii_fold(cleaned)

    # Check word-boundary acronyms before substring phrases (e.g. BD/BDD, POO, AI/IA)
    if re.search(r"\b(?:bd|bdd)\b", folded):
        return "Bases de données"
    if re.search(r"\b(?:poo|algo)\b", folded):
        return "Algorithmique"

    for canonical, keywords in UNIVERSITY_SUBJECT_NORMALIZATION_RULES:
        if any(kw in folded for kw in keywords):
            return canonical

    return cleaned[:64]


def extract_key_technical_modules(subjects: list[ExtractedSubjectGrade]) -> list[str]:
    """Return deduplicated ordered canonical technical domains found in extracted subjects."""
    seen: set[str] = set()
    modules: list[str] = []
    for subj in subjects:
        cat = subj.normalized_subject or normalize_university_subject(subj.name)
        if cat in _CORE_TECHNICAL_CATEGORIES and cat not in seen:
            seen.add(cat)
            modules.append(cat)
    return modules


def sanitize_student_name_inpdp(
    raw_name: Any,
    *,
    redact_pii: bool = True,
) -> tuple[str | None, bool]:
    """Enforce INPDP PII protection on student_name (always null when redacted or masked)."""
    if redact_pii:
        return None, True
    if raw_name is None:
        return None, True
    cleaned = str(raw_name).strip()
    if not cleaned:
        return None, True
    folded = _ascii_fold(cleaned)
    if (
        re.fullmatch(r"[\*\-\_xX#\.\s]+", cleaned)
        or re.search(r"\b\d{8}\b", cleaned)
        or any(pat in folded for pat in _PII_PLACEHOLDER_PATTERNS)
    ):
        return None, True
    return cleaned[:128], False


def validate_university_ects(
    *,
    raw_credits_acquired: Any,
    raw_credits_total: Any,
    diploma_stage: DiplomaStage,
    subjects: list[ExtractedSubjectGrade],
) -> EctsValidationSummary:
    """Validate university ECTS credits (0–180), stage ceilings, and subject-sum consistency."""
    notes: list[str] = []
    is_valid = True
    discrepancy = False
    expected_max = ECTS_MAX_BY_STAGE.get(diploma_stage, 180.0) or 180.0

    raw_acq_present = raw_credits_acquired is not None and str(raw_credits_acquired).strip() != ""
    credits_acquired: float | None = None
    if raw_acq_present:
        try:
            parsed_acq = round(_parse_decimal_number(raw_credits_acquired), 2)
            if parsed_acq < 0.0 or parsed_acq > 180.0:
                is_valid = False
                discrepancy = True
                notes.append(
                    f"ECTS credits_acquired ({parsed_acq}) is outside the valid [0, 180] range."
                )
            else:
                credits_acquired = parsed_acq
        except (TypeError, ValueError):
            is_valid = False
            discrepancy = True
            notes.append(f"Unparseable ECTS credits_acquired value: {raw_credits_acquired!r}.")

    credits_total: float | None = None
    if raw_credits_total is not None and str(raw_credits_total).strip() != "":
        try:
            parsed_tot = round(_parse_decimal_number(raw_credits_total), 2)
            if parsed_tot <= 0.0 or parsed_tot > 180.0:
                is_valid = False
                discrepancy = True
                notes.append(
                    f"ECTS credits_total ({parsed_tot}) is outside the valid (0, 180] range."
                )
            else:
                credits_total = parsed_tot
        except (TypeError, ValueError):
            is_valid = False
            discrepancy = True
            notes.append(f"Unparseable ECTS credits_total value: {raw_credits_total!r}.")

    subj_credit_vals = [s.credits_acquired for s in subjects if s.credits_acquired is not None]
    sum_subj: float | None = None
    if subj_credit_vals:
        raw_sum = round(sum(subj_credit_vals), 2)
        if raw_sum > 180.0:
            is_valid = False
            discrepancy = True
            notes.append(f"Sum of subject ECTS credits ({raw_sum}) exceeds 180 ECTS ceiling.")
        else:
            sum_subj = raw_sum

    if not raw_acq_present and credits_acquired is None and sum_subj is not None:
        if sum_subj <= expected_max and (credits_total is None or sum_subj <= credits_total):
            credits_acquired = sum_subj
            notes.append(
                f"Inferred total credits_acquired ({sum_subj}) from sum of extracted UE credits."
            )

    if credits_acquired is not None and credits_total is not None:
        if credits_acquired > credits_total:
            is_valid = False
            discrepancy = True
            notes.append(
                f"Acquired ECTS ({credits_acquired}) exceeds transcript credits_total "
                f"({credits_total})."
            )

    if credits_acquired is not None and credits_acquired > expected_max:
        is_valid = False
        discrepancy = True
        notes.append(
            f"Acquired ECTS ({credits_acquired}) exceeds stage {diploma_stage} ceiling "
            f"({expected_max} ECTS)."
        )

    if credits_acquired is not None and sum_subj is not None:
        all_subjects_have_credits = bool(subjects) and len(subj_credit_vals) == len(subjects)
        if all_subjects_have_credits and abs(credits_acquired - sum_subj) > 1.0:
            is_valid = False
            discrepancy = True
            notes.append(
                f"Printed credits_acquired ({credits_acquired}) mismatches sum of UE credits "
                f"({sum_subj})."
            )
        elif not all_subjects_have_credits and sum_subj > credits_acquired + 1.0:
            is_valid = False
            discrepancy = True
            notes.append(
                f"Partial sum of UE credits ({sum_subj}) exceeds total credits_acquired "
                f"({credits_acquired})."
            )

    return EctsValidationSummary(
        credits_acquired=credits_acquired,
        credits_total=credits_total,
        expected_max_credits=expected_max,
        sum_of_subject_credits=sum_subj,
        is_valid=is_valid,
        discrepancy_detected=discrepancy,
        validation_notes=notes,
    )


def _normalize_semester_code(raw_sem: Any) -> SemesterCode | None:
    if raw_sem is None:
        return None
    cleaned = _ascii_fold(str(raw_sem))
    for num in ("1", "2", "3", "4", "5", "6"):
        if cleaned in {f"s{num}", f"semestre {num}", f"semestre{num}", f"sem {num}", num}:
            return f"S{num}"  # type: ignore[return-value]
    if "annu" in cleaned:
        return "ANNUAL"
    return None


def _compute_semester_averages(
    raw_semesters: Any,
    subjects: list[ExtractedSubjectGrade],
) -> list[SemesterAverageSummary]:
    """Parse explicit semester averages or compute weighted S1/S2 averages from UE subjects."""
    parsed: list[SemesterAverageSummary] = []
    if isinstance(raw_semesters, list):
        for item in raw_semesters:
            if not isinstance(item, dict):
                continue
            sem_code = _normalize_semester_code(item.get("semester"))
            raw_avg = item.get("average")
            if sem_code is None or raw_avg is None:
                continue
            try:
                avg_val = round(_parse_decimal_number(raw_avg), 2)
                if not (0.0 <= avg_val <= 20.0):
                    continue
                cr_acq = (
                    round(_parse_decimal_number(item["credits_acquired"]), 2)
                    if item.get("credits_acquired") is not None
                    else None
                )
                cr_pos = (
                    round(_parse_decimal_number(item["credits_possible"]), 2)
                    if item.get("credits_possible") is not None
                    else None
                )
                parsed.append(
                    SemesterAverageSummary(
                        semester=sem_code,
                        average=avg_val,
                        credits_acquired=cr_acq,
                        credits_possible=cr_pos,
                    )
                )
            except (TypeError, ValueError):
                continue

    if parsed:
        return parsed

    # Derive semester averages from extracted subjects grouped by semester (S1..S6)
    by_sem: dict[SemesterCode, list[ExtractedSubjectGrade]] = {}
    for subj in subjects:
        if subj.semester is not None and subj.semester != "ANNUAL":
            by_sem.setdefault(subj.semester, []).append(subj)

    derived: list[SemesterAverageSummary] = []
    for sem_code in sorted(by_sem.keys()):
        sem_subjects = by_sem[sem_code]
        sem_avg = compute_tunisian_bac_average(sem_subjects)
        if sem_avg is None:
            continue
        cr_acq_list = [s.credits_acquired for s in sem_subjects if s.credits_acquired is not None]
        cr_pos_list = [s.credits_possible for s in sem_subjects if s.credits_possible is not None]
        cr_acq_sum = round(sum(cr_acq_list), 2) if cr_acq_list else None
        cr_pos_sum = round(sum(cr_pos_list), 2) if cr_pos_list else None
        derived.append(
            SemesterAverageSummary(
                semester=sem_code,
                average=sem_avg,
                credits_acquired=(
                    cr_acq_sum if (cr_acq_sum is not None and cr_acq_sum <= 60.0) else None
                ),
                credits_possible=(
                    cr_pos_sum if (cr_pos_sum is not None and cr_pos_sum <= 60.0) else None
                ),
            )
        )
    return derived


def _is_university_transcript_text(text: str) -> bool:
    """Detect whether digital PDF text represents a university (L1–L3/DUT/Prépa) transcript."""
    folded = _ascii_fold(text)
    if "baccalaureat" in folded and not any(
        strong in folded
        for strong in ("licence", "credits acquis", "ects", "semestre", "cycle preparatoire")
    ):
        return False
    hits = sum(1 for sig in _UNIVERSITY_TEXT_SIGNALS if sig in folded)
    return hits >= 2


def _parse_tunisian_bac_pdf_text(text: str) -> dict[str, Any]:
    """Deterministically parse structured fields from a Tunisian Baccalaureate digital PDF."""
    section_match = re.search(r"Section\s*[:\-]\s*(.+)", text, re.IGNORECASE)
    year_match = re.search(
        r"Session\s*(?:Principale|Contr[oô]le)?\s*[:\-]?\s*(20\d{2})",
        text,
        re.IGNORECASE,
    )
    session_type: TranscriptSessionType = "Principale"
    if re.search(r"Rattrapage", text, re.IGNORECASE):
        session_type = "Rattrapage"
    elif re.search(r"Contr[oô]le", text, re.IGNORECASE):
        session_type = "Contrôle"

    lycee_match = re.search(r"(?:[ÉE]tablissement|Lyc[ée]e)\s*[:\-]\s*(.+)", text, re.IGNORECASE)
    gov_match = re.search(r"(?:Gouvernorat|D[ée]l[ée]gation)\s*[:\-]\s*(.+)", text, re.IGNORECASE)
    avg_match = re.search(
        r"Moyenne\s+G[ée]n[ée]rale\s*[:\-]?\s*([0-2]?\d(?:[.,]\d{1,2})?)",
        text,
        re.IGNORECASE,
    )
    mention_match = re.search(
        r"Mention\s*[:\-]\s*(Tr[èe]s\s+Bien|Assez\s+Bien|Bien|Passable)",
        text,
        re.IGNORECASE,
    )

    bac_section = normalize_bac_section(section_match.group(1).strip() if section_match else None)
    section_coeffs = {
        _ascii_fold(k): v for k, v in TUNISIAN_BAC_COEFFICIENTS.get(bac_section, {}).items()
    }

    # Match rows formatted as: "Matière | Coeff | Note" or "Matière   4   17.50"
    subjects: list[dict[str, Any]] = []
    row_pattern = re.compile(
        r"^\s*([A-Za-zÀ-ÿ'\-() ]{3,64}?)\s*(?:\||\s{2,})\s*"
        r"(\d+(?:[.,]\d+)?)\s*(?:\||\s{2,})\s*"
        r"([0-2]?\d(?:[.,]\d{1,2})?)\s*(?:/\s*20)?\s*$"
    )
    skip_headers = {"matiere", "total", "moyenne", "somme"}

    for line in text.splitlines():
        m = row_pattern.match(line)
        if not m:
            continue
        subj_name = re.sub(r"\s+", " ", m.group(1)).strip(" -|:")
        folded_name = _ascii_fold(subj_name)
        if folded_name in skip_headers or folded_name.startswith("moyenne"):
            continue
        coeff_val = float(m.group(2).replace(",", "."))
        grade_val = float(m.group(3).replace(",", "."))
        if not (0.0 <= grade_val <= 20.0) or coeff_val <= 0:
            continue

        expected_coeff = section_coeffs.get(folded_name)
        conf = 0.97 if (expected_coeff is None or abs(expected_coeff - coeff_val) < 0.01) else 0.80
        subjects.append(
            {
                "name": subj_name,
                "grade": grade_val,
                "coefficient": coeff_val,
                "is_optional": "option" in subj_name.lower(),
                "confidence": conf,
            }
        )

    general_avg = float(avg_match.group(1).replace(",", ".")) if avg_match else None
    return {
        "document_type": "RELEVE_BAC",
        "diploma_stage": "BAC",
        "diploma_category": "BAC",
        "bac_section": bac_section,
        "session_year": year_match.group(1) if year_match else None,
        "session_type": session_type,
        "student_name": None,
        "institution": lycee_match.group(1).strip() if lycee_match else None,
        "governorate": gov_match.group(1).strip() if gov_match else None,
        "general_average": general_avg,
        "mention": mention_match.group(1).strip() if mention_match else infer_mention(general_avg),
        "subjects": subjects,
        "field_confidences": {
            "bac_section": 0.98 if section_match else 0.40,
            "session_year": 0.98 if year_match else 0.50,
            "general_average": 0.98 if avg_match else 0.40,
            "student_name": None,
            "institution": 0.96 if lycee_match else None,
        },
    }


def _parse_tunisian_university_pdf_text(
    text: str,
    *,
    expected_stage: str | None = None,
) -> dict[str, Any]:
    """Deterministically parse Tunisian university (Licence L1–L3 / DUT / Prépa) digital PDFs."""
    prog_match = re.search(
        r"(?:Dipl[oô]me|Fili[èe]re|Sp[ée]cialit[ée]|Parcours)\s*[:\-]\s*(.+)",
        text,
        re.IGNORECASE,
    )
    level_match = re.search(
        r"(?:Niveau\s+d['’]?[ée]tude|Niveau|Ann[ée]e\s+d['’]?[ée]tude)\s*[:\-]\s*(.+)",
        text,
        re.IGNORECASE,
    )
    year_match = re.search(
        r"(?:Ann[ée]e\s+universitaire\s*[:\-]?\s*)?(20\d{2}\s*[-/]\s*20\d{2})",
        text,
        re.IGNORECASE,
    )
    if not year_match:
        year_match = re.search(r"(?:Session|Ann[ée]e)\s*[:\-]?\s*(20\d{2})", text, re.IGNORECASE)

    session_type: TranscriptSessionType = "Principale"
    if re.search(r"Rattrapage", text, re.IGNORECASE):
        session_type = "Rattrapage"
    elif re.search(r"Contr[oô]le", text, re.IGNORECASE):
        session_type = "Contrôle"

    inst_match = re.search(
        r"(?:[ÉE]tablissement|Institut\s+Sup[ée]rieur|Facult[ée]|Universit[ée]|IPEI|ISET)"
        r"\s*[:\-]?\s*(.+)",
        text,
        re.IGNORECASE,
    )
    institution: str | None = None
    if inst_match:
        full_inst = inst_match.group(0).strip()
        institution = re.sub(r"^[ÉE]tablissement\s*[:\-]\s*", "", full_inst, flags=re.IGNORECASE)
        institution = institution.strip()[:200] or None

    gov_match = re.search(r"(?:Gouvernorat|Ville)\s*[:\-]\s*([A-Za-zÀ-ÿ \-]+)", text, re.IGNORECASE)
    if not gov_match:
        gov_match = re.search(
            r"\b(Sfax|Tunis|Sousse|Monastir|Nabeul|Bizerte|Gab[èe]s|Gafsa|Kairouan|Ariana|"
            r"Ben\s+Arous|Manouba|Mahdia|M[ée]denine)\s*,\s*le\s+\d",
            text,
            re.IGNORECASE,
        )

    avg_match = re.search(
        r"Moyenne\s+(?:G[ée]n[ée]rale|Annuelle)\s*[:\-]?\s*([0-2]?\d(?:[.,]\d{1,2})?)",
        text,
        re.IGNORECASE,
    )
    credits_ratio_match = re.search(
        r"(?:Cr[ée]dits?\s+Acquis|Total\s+Cr[ée]dits?|ECTS(?:\s+Acquis)?)\s*[:\-]?\s*"
        r"(\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)",
        text,
        re.IGNORECASE,
    )
    credits_match = re.search(
        r"(?:Cr[ée]dits?\s+Acquis|ECTS\s+Acquis|ECTS)\s*[:\-]?\s*(\d+(?:[.,]\d+)?)",
        text,
        re.IGNORECASE,
    )
    credits_total_match = re.search(
        r"(?:Total\s+Cr[ée]dits?|Cr[ée]dits?\s+Inscrits?)\s*[:\-]?\s*(\d+(?:[.,]\d+)?)",
        text,
        re.IGNORECASE,
    )
    if not credits_total_match:
        credits_total_match = re.search(
            r"^\s*Total\s*(?:\||\s{2,})\s*(?:-|\s)*\s*(\d{2,3})\s*$",
            text,
            re.IGNORECASE | re.MULTILINE,
        )

    mention_match = re.search(
        r"Mention\s*[:\-]\s*(Tr[èe]s\s+Bien|Assez\s+Bien|Bien|Passable)",
        text,
        re.IGNORECASE,
    )
    jury_match = re.search(
        r"(?:D[ée]cision\s+(?:de\s+)?Jury(?:\s+d['’]?examen)?|R[ée]sultat)\s*[:\-]\s*"
        r"([A-Za-zÀ-ÿ ]{3,48})",
        text,
        re.IGNORECASE,
    )

    program_title = prog_match.group(1).strip() if prog_match else None
    raw_level = level_match.group(1).strip() if level_match else None
    diploma_stage, diploma_category = normalize_diploma_stage(
        raw_level,
        document_type="RELEVE_UNIVERSITAIRE",
        program_title=program_title,
        text_hint=text[:1000],
        expected_stage=expected_stage,
    )

    # Parse explicit semester averages if printed (e.g. "Moyenne Semestre 1 : 10.09")
    explicit_semesters: list[dict[str, Any]] = []
    for sem_m in re.finditer(
        r"Moyenne\s+(?:du\s+)?(?:Semestre|S)\s*([1-6])\s*[:\-]?\s*([0-2]?\d(?:[.,]\d{1,2})?)",
        text,
        re.IGNORECASE,
    ):
        sem_num = sem_m.group(1)
        sem_val = float(sem_m.group(2).replace(",", "."))
        if 0.0 <= sem_val <= 20.0:
            explicit_semesters.append({"semester": f"S{sem_num}", "average": round(sem_val, 2)})

    # Parse UE / module table rows while tracking active Semestre header (S1..S6)
    subjects: list[dict[str, Any]] = []
    current_semester: SemesterCode | None = None
    skip_headers = {
        "unites",
        "unite",
        "matiere",
        "module",
        "libelle",
        "total",
        "moyenne",
        "moyenne generale",
        "moyenne annuelle",
        "credits acquis",
        "somme",
    }

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        sem_hdr = re.match(r"^(?:Semestre|S)\s*[:\-]?\s*([1-6])\b", line, re.IGNORECASE)
        if sem_hdr and "|" not in line and not re.search(r"\d+[.,]\d+", line):
            current_semester = f"S{sem_hdr.group(1)}"  # type: ignore[assignment]
            continue

        parts = [p.strip() for p in re.split(r"\s*\|\s*|\s{2,}", line) if p.strip()]
        if len(parts) < 3:
            continue

        subj_name = parts[0].strip(" -|:")
        folded_name = _ascii_fold(subj_name)
        if (
            len(subj_name) < 2
            or folded_name in skip_headers
            or folded_name.startswith("moyenne")
            or folded_name.startswith("credits")
            or folded_name.startswith("diplome")
            or folded_name.startswith("niveau")
        ):
            continue

        # Parse trailing columns (numeric values or '-'/'*' placeholders)
        tokens = parts[1:]
        nums: list[float | None] = []
        valid_row = True
        for tok in tokens:
            cleaned_tok = re.sub(r"\s*(?:/\s*20|ects|cr\.?)$", "", tok, flags=re.IGNORECASE).strip()
            if cleaned_tok in {"-", "--", "*", "*****", "N/A", "n/a"}:
                nums.append(None)
                continue
            # Ignore regime markers like MX / CC / EX inside ISIMS tables
            if cleaned_tok.upper() in {"MX", "CC", "EX", "TP", "TD"}:
                continue
            try:
                nums.append(_parse_decimal_number(cleaned_tok))
            except ValueError:
                valid_row = False
                break

        if not valid_row or len(nums) < 2:
            continue

        coeff_val = nums[0]
        if coeff_val is None or coeff_val <= 0 or coeff_val > 30.0:
            continue

        grade_val: float | None = None
        cr_possible: float | None = None
        cr_acquired: float | None = None
        session_used: TranscriptSessionType = "Principale"

        if len(nums) >= 6:
            # ISIMS 6+ col layout: Coef | Cr | Moy S.P | Cr.Acq S.P | Moy S.R | Cr.Acq S.R
            cr_possible = nums[1]
            moy_sp, cr_sp = nums[2], nums[3]
            moy_sr, cr_sr = nums[4], nums[5]
            if moy_sr is not None and (moy_sp is None or moy_sr >= moy_sp):
                grade_val = moy_sr
                cr_acquired = cr_sr if cr_sr is not None else cr_sp
                session_used = "Rattrapage"
            else:
                grade_val = moy_sp
                cr_acquired = cr_sp
        elif len(nums) == 5:
            # 5-col layout: Coef | Cr | Moy S.P | Cr.Acq S.P | Moy S.R (or Coef | Cr | Moy | Cr.Acq)
            cr_possible = nums[1]
            moy_sp, cr_sp, moy_sr = nums[2], nums[3], nums[4]
            if moy_sr is not None and moy_sp is not None and moy_sr >= moy_sp:
                grade_val = moy_sr
                cr_acquired = cr_sp
                session_used = "Rattrapage"
            else:
                grade_val = moy_sp
                cr_acquired = cr_sp
        elif len(nums) == 4:
            # 4-col layout: Coef | Cr | Moy | Cr.Acq
            cr_possible = nums[1]
            grade_val = nums[2]
            cr_acquired = nums[3]
        elif len(nums) == 3:
            # 3-col layout: Coef | Moy | Cr.Acq
            grade_val = nums[1]
            cr_acquired = nums[2]
        else:
            # 2-col layout (Prépa / simple): Coef | Moy
            grade_val = nums[1]

        if grade_val is None or not (0.0 <= grade_val <= 20.0):
            continue
        if cr_possible is not None and not (0.0 <= cr_possible <= 60.0):
            cr_possible = None
        if cr_acquired is not None and not (0.0 <= cr_acquired <= 60.0):
            cr_acquired = None

        subjects.append(
            {
                "name": subj_name,
                "semester": current_semester,
                "grade": round(grade_val, 2),
                "coefficient": round(coeff_val, 2),
                "credits_acquired": round(cr_acquired, 2) if cr_acquired is not None else None,
                "credits_possible": round(cr_possible, 2) if cr_possible is not None else None,
                "session_used": session_used,
                "is_optional": False,
                "confidence": 0.96,
            }
        )

    general_avg = float(avg_match.group(1).replace(",", ".")) if avg_match else None
    credits_acq: float | None = None
    credits_tot: float | None = None
    if credits_ratio_match:
        credits_acq = float(credits_ratio_match.group(1).replace(",", "."))
        credits_tot = float(credits_ratio_match.group(2).replace(",", "."))
    else:
        if credits_match:
            credits_acq = float(credits_match.group(1).replace(",", "."))
        if credits_total_match:
            credits_tot = float(credits_total_match.group(1).replace(",", "."))

    session_year = (
        re.sub(r"\s+", "", year_match.group(1)).replace("/", "-") if year_match else None
    )
    has_stage_signal = bool(level_match or expected_stage or diploma_stage != "OTHER")
    has_credits_signal = credits_acq is not None or any(
        s.get("credits_acquired") is not None for s in subjects
    )

    return {
        "document_type": "RELEVE_UNIVERSITAIRE",
        "diploma_stage": diploma_stage,
        "diploma_category": diploma_category,
        "bac_section": None,
        "program_title": program_title,
        "session_year": session_year,
        "session_type": session_type,
        "student_name": None,
        "institution": institution,
        "governorate": gov_match.group(1).strip().title() if gov_match else None,
        "general_average": general_avg,
        "semester_averages": explicit_semesters,
        "credits_acquired": credits_acq,
        "credits_total": credits_tot,
        "mention": mention_match.group(1).strip() if mention_match else infer_mention(general_avg),
        "jury_decision": jury_match.group(1).strip() if jury_match else None,
        "subjects": subjects,
        "field_confidences": {
            "bac_section": 1.0,
            "diploma_stage": 0.98 if has_stage_signal else 0.55,
            "program_title": 0.98 if program_title else 0.50,
            "session_year": 0.98 if session_year else 0.50,
            "general_average": 0.98 if avg_match else 0.40,
            "credits_acquired": 0.97 if has_credits_signal else 0.85,
            "student_name": None,
            "institution": 0.96 if institution else None,
        },
    }


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _salvage_truncated_vlm_json(text: str) -> dict[str, Any] | None:
    """Attempt to close an object/array JSON payload truncated by max_tokens."""
    start = text.find("{")
    if start == -1:
        return None
    snippet = text[start:]

    in_string = False
    escape = False
    stack: list[str] = []
    # Track stack depth & index after each complete top-level or array-element boundary
    last_clean_end = -1
    last_clean_stack: list[str] = []

    for idx, ch in enumerate(snippet):
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                break
            expected = "{" if ch == "}" else "["
            if stack[-1] == expected:
                stack.pop()
                if not stack:
                    # Complete root object
                    try:
                        parsed = json.loads(snippet[: idx + 1])
                        return parsed if isinstance(parsed, dict) else None
                    except json.JSONDecodeError:
                        return None
                last_clean_end = idx + 1
                last_clean_stack = list(stack)
        elif ch == ",":
            last_clean_end = idx
            last_clean_stack = list(stack)

    if last_clean_end <= 0:
        return None

    candidate = snippet[:last_clean_end].rstrip().rstrip(",")
    closing = "".join("}" if opener == "{" else "]" for opener in reversed(last_clean_stack))
    repaired = re.sub(r",\s*([}\]])", r"\1", candidate + closing)
    try:
        parsed = json.loads(repaired)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        parsed["_vlm_truncated"] = True
        return parsed
    return None


def _parse_vlm_json_payload(raw_text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from VLM output, tolerating prose, fences, and truncation."""
    text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        first_brace = text.find("{")
        if first_brace == -1:
            raise ValueError("No JSON object found in VLM response.")
        last_brace = text.rfind("}")
        candidate = (
            text[first_brace : last_brace + 1] if last_brace > first_brace else text[first_brace:]
        )

    for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
        try:
            parsed = json.loads(attempt)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    salvaged = _salvage_truncated_vlm_json(candidate)
    if salvaged is not None:
        logger.warning(
            "VLM JSON output was truncated (len=%d) and salvaged with %d subjects.",
            len(raw_text),
            len(salvaged.get("subjects") or []),
        )
        return salvaged

    raise ValueError("VLM response could not be parsed as a valid JSON object.")


async def _call_vlm_openai_compatible(
    *,
    image_data_uri: str | None = None,
    pdf_text: str | None = None,
    transcript_hint: TranscriptHint = "auto",
) -> tuple[dict[str, Any], str]:
    """Call OpenAI-compatible Vision API (Ollama qwen2.5vl:7b or Groq qwen/qwen3.8-27b)."""
    url = f"{settings.effective_vlm_base_url}/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if settings.effective_vlm_api_key:
        headers["Authorization"] = f"Bearer {settings.effective_vlm_api_key}"

    if transcript_hint == "university":
        prompt_text = (
            "Extrais au format JSON toutes les métadonnées universitaires (diploma_stage "
            "L1/L2/L3/PREPA_1/PREPA_2/M1, diploma_category LICENCE/DUT/PREPA/MASTER, "
            "program_title, credits_acquired ECTS, credits_total, semester_averages S1/S2, "
            "moyenne générale, mention, décision de jury) et toutes les Unités d'Enseignement "
            "(en privilégiant la session de rattrapage si supérieure) avec scores de confiance "
            "et anonymisation INPDP stricte (student_name: null)."
        )
    elif transcript_hint == "bac":
        prompt_text = (
            "Extrais toutes les matières, notes, coefficients, moyenne générale et scores "
            "de confiance de ce relevé de notes du Baccalauréat Tunisien au format JSON "
            "(anonymisation INPDP : student_name: null si masqué)."
        )
    else:
        prompt_text = (
            "Identifie automatiquement s'il s'agit d'un relevé du Baccalauréat Tunisien "
            "(RELEVE_BAC) ou d'un relevé universitaire tunisien L1–L3 / DUT / Prépa / Master "
            "(RELEVE_UNIVERSITAIRE), puis extrais toutes les notes, coefficients, crédits ECTS, "
            "moyennes semestrielles/générale et scores de confiance au format JSON "
            "(anonymisation INPDP : student_name: null)."
        )

    user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    if image_data_uri:
        user_content.append({"type": "image_url", "image_url": {"url": image_data_uri}})
    if pdf_text:
        user_content.append(
            {"type": "text", "text": f"[TEXTE EXTRAIT DU PDF]\n{pdf_text[:6000]}"}
        )

    request_body = {
        "model": settings.VLM_MODEL,
        "messages": [
            {"role": "system", "content": VLM_TRANSCRIPT_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.0,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
    }

    try:
        async with httpx.AsyncClient(timeout=settings.VLM_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, headers=headers, json=request_body)
    except httpx.TimeoutException as exc:
        logger.warning("VLM request timed out after %ss: %s", settings.VLM_TIMEOUT_SECONDS, exc)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="The Vision LLM timed out while extracting transcript grades.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("VLM HTTP transport error: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to reach the configured Vision LLM provider.",
        ) from exc

    if resp.status_code != 200:
        logger.warning("VLM provider returned HTTP %s: %s", resp.status_code, resp.text[:200])
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Vision LLM provider returned error status {resp.status_code}.",
        )

    raw_content = ""
    finish_reason = None
    try:
        payload = resp.json()
        choice = payload["choices"][0]
        finish_reason = choice.get("finish_reason")
        raw_content = str(choice["message"]["content"])
        parsed_json = _parse_vlm_json_payload(raw_content)
        model_used = str(payload.get("model") or settings.VLM_MODEL)
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning(
            "VLM JSON parse failed (model=%s, finish_reason=%s, len=%d): head=%r tail=%r",
            settings.VLM_MODEL,
            finish_reason,
            len(raw_content),
            raw_content[:250],
            raw_content[-200:] if len(raw_content) > 250 else "",
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Malformed JSON payload received from Vision LLM provider.",
        ) from exc

    return parsed_json, model_used


def _assemble_validated_result(
    raw_data: dict[str, Any],
    *,
    file_name: str,
    content_type: str,
    file_size_bytes: int,
    extraction_source: ExtractionSource,
    model_used: str,
    latency_ms: int,
    declared_average: float | None = None,
    initial_warnings: list[str] | None = None,
    transcript_hint: TranscriptHint = "auto",
    expected_stage: str | None = None,
    redact_pii: bool = True,
) -> BacTranscriptExtractionResult:
    """Validate extracted fields, recompute weighted averages & ECTS, and compute HITL flags."""
    warnings = list(initial_warnings or [])
    threshold = settings.VLM_CONFIDENCE_THRESHOLD

    raw_doc_type = str(raw_data.get("document_type") or "").strip().upper()
    if raw_doc_type == "RELEVE_UNIVERSITAIRE":
        document_type: DocumentType = "RELEVE_UNIVERSITAIRE"
    elif raw_doc_type == "RELEVE_BAC":
        document_type = "RELEVE_BAC"
    elif transcript_hint == "university":
        document_type = "RELEVE_UNIVERSITAIRE"
    elif raw_data.get("program_title") or raw_data.get("credits_acquired") is not None:
        document_type = "RELEVE_UNIVERSITAIRE"
    else:
        document_type = "RELEVE_BAC"

    program_title = (
        str(raw_data["program_title"]).strip()[:256] if raw_data.get("program_title") else None
    )
    diploma_stage, diploma_category = normalize_diploma_stage(
        raw_data.get("diploma_stage"),
        document_type=document_type,
        program_title=program_title,
        text_hint=raw_data.get("diploma_category"),
        expected_stage=expected_stage,
    )

    bac_section: BacSection | None = (
        normalize_bac_section(raw_data.get("bac_section"))
        if document_type == "RELEVE_BAC" or raw_data.get("bac_section")
        else None
    )
    raw_session_type = str(raw_data.get("session_type") or "Principale")
    valid_sessions = ("Principale", "Contrôle", "Rattrapage", "Inconnue")
    session_type: TranscriptSessionType = (
        raw_session_type if raw_session_type in valid_sessions else "Inconnue"  # type: ignore[assignment]
    )

    subjects: list[ExtractedSubjectGrade] = []
    low_conf_fields: list[str] = []

    for row in raw_data.get("subjects") or []:
        if not isinstance(row, dict):
            continue
        try:
            raw_grade = row.get("grade")
            if raw_grade is None or str(raw_grade).strip().startswith("*"):
                continue
            grade_val = round(_parse_decimal_number(raw_grade), 2)
            raw_name = str(row["name"]).strip()
            if document_type == "RELEVE_UNIVERSITAIRE":
                canonical_name = re.sub(r"\s+", " ", raw_name)[:128]
                normalized_subj = normalize_university_subject(canonical_name)
                provided_coeff = row.get("coefficient")
                coeff_val = (
                    round(_parse_decimal_number(provided_coeff), 2)
                    if provided_coeff is not None and str(provided_coeff).strip() != ""
                    else 1.0
                )
                # University LMD "UE Optionnelle" counts with full grade * coeff (never Bac bonus)
                is_opt = False
            else:
                canonical_name, coeff_val, is_opt = resolve_tunisian_subject_and_coefficient(
                    raw_name,
                    bac_section or "Autre",
                    provided_coeff=row.get("coefficient"),
                    provided_optional=row.get("is_optional"),
                )
                normalized_subj = canonical_name

            conf_val = round(_parse_decimal_number(row.get("confidence", 0.5)), 3)
            raw_cr = row.get("credits_acquired")
            subj_credits = (
                round(_parse_decimal_number(raw_cr), 2)
                if raw_cr is not None and str(raw_cr).strip() != ""
                else None
            )
            raw_cr_pos = row.get("credits_possible")
            subj_credits_pos = (
                round(_parse_decimal_number(raw_cr_pos), 2)
                if raw_cr_pos is not None and str(raw_cr_pos).strip() != ""
                else None
            )
            sem_code = _normalize_semester_code(row.get("semester"))
            raw_sess_used = row.get("session_used")
            sess_used: TranscriptSessionType | None = (
                raw_sess_used  # type: ignore[assignment]
                if raw_sess_used in valid_sessions
                else None
            )
            needs_confirm = conf_val < threshold
            weighted = (
                round(max(0.0, grade_val - 10.0) * coeff_val, 2)
                if is_opt
                else round(grade_val * coeff_val, 2)
            )
            subj = ExtractedSubjectGrade(
                name=canonical_name,
                normalized_subject=normalized_subj,
                semester=sem_code,
                grade=grade_val,
                grade_scale=20.0,
                coefficient=coeff_val,
                weighted_points=weighted,
                credits_acquired=subj_credits,
                credits_possible=subj_credits_pos,
                session_used=sess_used,
                is_optional=is_opt,
                confidence=conf_val,
                needs_confirmation=needs_confirm,
            )
            subjects.append(subj)
            if needs_confirm:
                low_conf_fields.append(f"subject:{subj.name}")
        except (KeyError, TypeError, ValueError):
            warnings.append("Skipped malformed subject row returned during extraction.")

    student_name, pii_redacted = sanitize_student_name_inpdp(
        raw_data.get("student_name"),
        redact_pii=redact_pii,
    )

    raw_fc = raw_data.get("field_confidences") or {}
    default_bac_conf = 1.0 if document_type == "RELEVE_UNIVERSITAIRE" else 0.5
    fc = TranscriptFieldConfidence(
        bac_section=round(float(raw_fc.get("bac_section", default_bac_conf)), 3),
        session_year=round(float(raw_fc.get("session_year", 0.5)), 3),
        general_average=round(float(raw_fc.get("general_average", 0.5)), 3),
        student_name=(
            None
            if student_name is None
            else (
                round(float(raw_fc["student_name"]), 3)
                if raw_fc.get("student_name") is not None
                else None
            )
        ),
        institution=(
            round(float(raw_fc["institution"]), 3)
            if raw_fc.get("institution") is not None
            else None
        ),
        diploma_stage=(
            round(float(raw_fc["diploma_stage"]), 3)
            if raw_fc.get("diploma_stage") is not None
            else None
        ),
        program_title=(
            round(float(raw_fc["program_title"]), 3)
            if raw_fc.get("program_title") is not None
            else None
        ),
        credits_acquired=(
            round(float(raw_fc["credits_acquired"]), 3)
            if raw_fc.get("credits_acquired") is not None
            else None
        ),
    )

    if document_type == "RELEVE_UNIVERSITAIRE":
        checked_fields = (
            "session_year",
            "general_average",
            "diploma_stage",
            "program_title",
            "credits_acquired",
            "institution",
        )
    else:
        checked_fields = (
            "bac_section",
            "session_year",
            "general_average",
            "student_name",
            "institution",
        )

    all_confidences: list[float] = []
    for fname in checked_fields:
        val = getattr(fc, fname)
        if val is not None:
            all_confidences.append(val)
            if val < threshold:
                low_conf_fields.append(fname)
    all_confidences.extend(s.confidence for s in subjects)

    min_conf = round(min(all_confidences), 3) if all_confidences else 0.0
    overall_conf = round(sum(all_confidences) / len(all_confidences), 3) if all_confidences else 0.0

    raw_avg = raw_data.get("general_average")
    general_average = round(_parse_decimal_number(raw_avg), 2) if raw_avg is not None else None
    calculated_average = compute_tunisian_bac_average(subjects)

    discrepancy: float | None = None
    discrepancy_detected = False
    if general_average is not None and calculated_average is not None:
        discrepancy = round(abs(general_average - calculated_average), 2)
        if discrepancy > DISCREPANCY_TOLERANCE:
            discrepancy_detected = True
            warnings.append(
                f"Discrepancy between printed average ({general_average:.2f}) and "
                f"weighted average ({calculated_average:.2f}): delta={discrepancy:.2f}."
            )

    if declared_average is not None and general_average is not None:
        decl_delta = round(abs(general_average - declared_average), 2)
        if decl_delta > DISCREPANCY_TOLERANCE:
            discrepancy_detected = True
            discrepancy = max(discrepancy or 0.0, decl_delta)
            warnings.append(
                f"Discrepancy between extracted average ({general_average:.2f}) and "
                f"candidate declared average ({declared_average:.2f}): delta={decl_delta:.2f}."
            )

    ects_validation: EctsValidationSummary | None = None
    total_credits: float | None = None
    credits_total: float | None = None
    semester_averages: list[SemesterAverageSummary] = []
    key_technical_modules: list[str] = []

    if document_type == "RELEVE_UNIVERSITAIRE":
        ects_validation = validate_university_ects(
            raw_credits_acquired=raw_data.get("credits_acquired"),
            raw_credits_total=raw_data.get("credits_total"),
            diploma_stage=diploma_stage,
            subjects=subjects,
        )
        total_credits = ects_validation.credits_acquired
        credits_total = ects_validation.credits_total
        if ects_validation.validation_notes:
            warnings.extend(ects_validation.validation_notes)
        if ects_validation.discrepancy_detected and "credits_acquired" not in low_conf_fields:
            low_conf_fields.append("credits_acquired")
        semester_averages = _compute_semester_averages(
            raw_data.get("semester_averages"),
            subjects,
        )
        key_technical_modules = extract_key_technical_modules(subjects)
    else:
        raw_total_credits = raw_data.get("credits_acquired")
        if raw_total_credits is not None and str(raw_total_credits).strip() != "":
            parsed_cr = round(_parse_decimal_number(raw_total_credits), 2)
            if 0.0 <= parsed_cr <= 180.0:
                total_credits = parsed_cr

    if not subjects:
        warnings.append(
            "No subject grades could be extracted automatically; manual entry required."
        )

    if raw_data.get("_vlm_truncated"):
        warnings.append(
            "VLM JSON output was truncated and partially salvaged; manual verification recommended."
        )

    ects_flag = bool(ects_validation and ects_validation.discrepancy_detected)
    needs_manual_review = (
        bool(low_conf_fields)
        or discrepancy_detected
        or ects_flag
        or not subjects
        or min_conf < threshold
        or bool(raw_data.get("_vlm_truncated"))
    )
    verification_status = "MISMATCH_RH" if (discrepancy_detected or ects_flag) else "PENDING"

    return BacTranscriptExtractionResult(
        document_type=document_type,
        diploma_stage=diploma_stage,
        diploma_category=diploma_category,
        bac_section=bac_section,
        program_title=program_title,
        session_year=(
            str(raw_data["session_year"]).strip() if raw_data.get("session_year") else None
        ),
        session_type=session_type,
        student_name=student_name,
        institution=(
            str(raw_data["institution"]).strip() if raw_data.get("institution") else None
        ),
        governorate=(
            str(raw_data["governorate"]).strip() if raw_data.get("governorate") else None
        ),
        general_average=general_average,
        calculated_average=calculated_average,
        declared_average=round(declared_average, 2) if declared_average is not None else None,
        average_discrepancy=discrepancy,
        discrepancy_detected=discrepancy_detected,
        semester_averages=semester_averages,
        credits_acquired=total_credits,
        credits_total=credits_total,
        ects_validation=ects_validation,
        key_technical_modules=key_technical_modules,
        pii_redacted=pii_redacted,
        mention=normalize_mention(raw_data.get("mention"), general_average or calculated_average),
        jury_decision=(
            str(raw_data["jury_decision"]).strip() if raw_data.get("jury_decision") else None
        ),
        subjects=subjects,
        field_confidences=fc,
        overall_confidence=overall_conf,
        min_confidence=min_conf,
        low_confidence_fields=low_conf_fields,
        needs_manual_review=needs_manual_review,
        verification_status=verification_status,
        extraction_source=extraction_source,
        model_used=model_used,
        file_name=file_name,
        content_type=content_type,
        file_size_bytes=file_size_bytes,
        latency_ms=max(1, latency_ms),
        warnings=warnings,
    )


async def extract_transcript(
    raw_bytes: bytes,
    *,
    file_name: str,
    declared_content_type: str | None = None,
    declared_average: float | None = None,
    transcript_hint: TranscriptHint = "auto",
    expected_stage: str | None = None,
    redact_pii: bool = True,
) -> BacTranscriptExtractionResult:
    """Unified VISION 1.4_Reader extractor supporting Tunisian Bac & University transcripts."""
    start_ns = time.perf_counter_ns()
    mime_type = validate_uploaded_transcript(
        raw_bytes,
        file_name=file_name,
        declared_content_type=declared_content_type,
    )

    vlm_provider = settings.VLM_PROVIDER.lower().strip()
    has_live_key = vlm_provider == "ollama" or (
        vlm_provider == "openai_compatible" and bool(settings.effective_vlm_api_key)
    )

    if mime_type == "application/pdf":
        pdf_text, page_count, embedded_img = await asyncio.to_thread(
            _extract_pdf_content, raw_bytes
        )
        warnings = []
        if has_live_key and embedded_img is not None and not pdf_text:
            # Real scanned PDF (e.g. official Tunisian Bac or ISIMS Sfax scan): extract scan image
            img_mime = _detect_magic_mime(embedded_img) or "image/jpeg"
            data_uri, _ = await asyncio.to_thread(_prepare_image_data_uri, embedded_img, img_mime)
            raw_json, model_used = await _call_vlm_openai_compatible(
                image_data_uri=data_uri,
                transcript_hint=transcript_hint,
            )
            source: ExtractionSource = "vlm_live"
        elif has_live_key and pdf_text:
            try:
                raw_json, model_used = await _call_vlm_openai_compatible(
                    pdf_text=pdf_text,
                    transcript_hint=transcript_hint,
                )
                source = "vlm_live"
            except HTTPException as exc:
                if (
                    exc.status_code
                    in {status.HTTP_502_BAD_GATEWAY, status.HTTP_504_GATEWAY_TIMEOUT}
                    and settings.VLM_FALLBACK_TO_LOCAL_PARSER
                ):
                    logger.warning(
                        "Live VLM unavailable for digital PDF (%s); falling back to local parser.",
                        exc.detail,
                    )
                    is_univ = transcript_hint == "university" or (
                        transcript_hint == "auto" and _is_university_transcript_text(pdf_text)
                    )
                    if is_univ:
                        raw_json = _parse_tunisian_university_pdf_text(
                            pdf_text,
                            expected_stage=expected_stage,
                        )
                        model_used = "smartcampus-pdf-university-parser-v2"
                    else:
                        raw_json = _parse_tunisian_bac_pdf_text(pdf_text)
                        model_used = "smartcampus-pdf-bac-parser-v1"
                    source = "pdf_text_parser"
                    warnings.append(
                        "Live VLM endpoint unreachable; fell back to deterministic digital PDF "
                        "transcript parser."
                    )
                else:
                    raise
        elif pdf_text and settings.VLM_FALLBACK_TO_LOCAL_PARSER:
            is_univ = transcript_hint == "university" or (
                transcript_hint == "auto" and _is_university_transcript_text(pdf_text)
            )
            if is_univ:
                raw_json = _parse_tunisian_university_pdf_text(
                    pdf_text,
                    expected_stage=expected_stage,
                )
                model_used = "smartcampus-pdf-university-parser-v2"
            else:
                raw_json = _parse_tunisian_bac_pdf_text(pdf_text)
                model_used = "smartcampus-pdf-bac-parser-v1"
            source = "pdf_text_parser"
            if page_count > 1:
                warnings.append(f"Multi-page PDF detected ({page_count} pages); parsed all text.")
        elif not has_live_key and not settings.VLM_FALLBACK_TO_LOCAL_PARSER:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="VLM_API_KEY is not configured and local PDF fallback is disabled.",
            )
        else:
            # Scanned image-only PDF with no embedded text layer and no live VLM key
            doc_type_fallback = (
                "RELEVE_UNIVERSITAIRE" if transcript_hint == "university" else "RELEVE_BAC"
            )
            raw_json = {
                "document_type": doc_type_fallback,
                "bac_section": None if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else "Autre",
                "subjects": [],
                "field_confidences": {
                    "bac_section": 0.0,
                    "session_year": 0.0,
                    "general_average": 0.0,
                    "diploma_stage": 0.0 if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else None,
                    "program_title": 0.0 if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else None,
                },
            }
            model_used = "smartcampus-vlm-unconfigured"
            source = "image_fallback"
            warnings = [
                "Scanned PDF contains raster page image(s) without embedded text and no live VLM "
                "provider is active (VLM_API_KEY is unset). Configure local keyless Ollama "
                "(VLM_PROVIDER=ollama, VLM_MODEL=qwen2.5vl:7b) or set VLM_API_KEY."
            ]
    else:
        data_uri, (width, height) = await asyncio.to_thread(
            _prepare_image_data_uri, raw_bytes, mime_type
        )
        warnings = []
        if min(width, height) < 400:
            warnings.append(
                f"Low-resolution transcript scan detected ({width}x{height}px); "
                "manual review recommended."
            )
        if has_live_key:
            raw_json, model_used = await _call_vlm_openai_compatible(
                image_data_uri=data_uri,
                transcript_hint=transcript_hint,
            )
            source = "vlm_live"
        elif settings.VLM_FALLBACK_TO_LOCAL_PARSER:
            # Honest zero-hallucination behavior: never fabricate grades from a raster image
            doc_type_fallback = (
                "RELEVE_UNIVERSITAIRE" if transcript_hint == "university" else "RELEVE_BAC"
            )
            raw_json = {
                "document_type": doc_type_fallback,
                "bac_section": None if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else "Autre",
                "subjects": [],
                "field_confidences": {
                    "bac_section": 0.0,
                    "session_year": 0.0,
                    "general_average": 0.0,
                    "diploma_stage": 0.0 if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else None,
                    "program_title": 0.0 if doc_type_fallback == "RELEVE_UNIVERSITAIRE" else None,
                },
            }
            model_used = "smartcampus-image-fallback-v1"
            source = "image_fallback"
            warnings.append(
                "No live VLM provider is active (VLM_API_KEY is unset); raster image OCR requires "
                "local Ollama Vision (VLM_PROVIDER=ollama, VLM_MODEL=qwen2.5vl:7b, keyless) or an "
                "OpenAI-compatible VLM_API_KEY, or upload a digital PDF."
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="VLM_API_KEY is not configured and image fallback is disabled.",
            )

    elapsed_ms = max(1, int((time.perf_counter_ns() - start_ns) / 1_000_000))
    return _assemble_validated_result(
        raw_json,
        file_name=file_name,
        content_type=mime_type,
        file_size_bytes=len(raw_bytes),
        extraction_source=source,
        model_used=model_used,
        latency_ms=elapsed_ms,
        declared_average=declared_average,
        initial_warnings=warnings,
        transcript_hint=transcript_hint,
        expected_stage=expected_stage,
        redact_pii=redact_pii,
    )


async def extract_bac_transcript(
    raw_bytes: bytes,
    *,
    file_name: str,
    declared_content_type: str | None = None,
    declared_average: float | None = None,
) -> BacTranscriptExtractionResult:
    """Validate and extract Tunisian Bac (or auto-detected university) transcript grades."""
    return await extract_transcript(
        raw_bytes,
        file_name=file_name,
        declared_content_type=declared_content_type,
        declared_average=declared_average,
        transcript_hint="auto",
    )


async def extract_university_transcript(
    raw_bytes: bytes,
    *,
    file_name: str,
    declared_content_type: str | None = None,
    declared_average: float | None = None,
    expected_stage: str | None = None,
) -> BacTranscriptExtractionResult:
    """Validate and extract Tunisian University (L1–L3 / DUT / Prépa / M1) transcript grades."""
    return await extract_transcript(
        raw_bytes,
        file_name=file_name,
        declared_content_type=declared_content_type,
        declared_average=declared_average,
        transcript_hint="university",
        expected_stage=expected_stage,
    )


def get_vlm_health() -> VlmHealthResponse:
    """Return current VLM configuration and readiness status."""
    provider = settings.VLM_PROVIDER.lower().strip()
    has_key = bool(settings.effective_vlm_api_key)
    if provider == "ollama" or (provider == "openai_compatible" and has_key):
        vlm_status = "ready"
    elif settings.VLM_FALLBACK_TO_LOCAL_PARSER:
        vlm_status = "local_pdf_fallback"
    else:
        vlm_status = "misconfigured"

    return VlmHealthResponse(
        status=vlm_status,
        provider=provider,
        model=settings.VLM_MODEL,
        base_url=settings.effective_vlm_base_url,
        api_key_configured=has_key,
        confidence_threshold=settings.VLM_CONFIDENCE_THRESHOLD,
        max_file_size_bytes=settings.VLM_MAX_FILE_SIZE_BYTES,
        supported_mime_types=list(SUPPORTED_MIME_TYPES),
        local_pdf_fallback_enabled=settings.VLM_FALLBACK_TO_LOCAL_PARSER,
    )
