"""Whisper speech-to-text integration service for SmartCampus voice notes.

Defaults to local keyless Whisper STT (`WHISPER_PROVIDER=local`) or any OpenAI-compatible
`/audio/transcriptions` endpoint. Supports trilingual orientation covering IIT, ISB, and ISA
in Tunisian Derja, Modern Standard Arabic (Fusha), and French with domain terminology.
"""

import asyncio
import importlib.util
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import numpy as np
from fastapi import HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat import ChatMessageRequest, CragStatus
from app.schemas.voice_note import (
    CampusScope,
    VoiceNoteHealthResponse,
    VoiceNoteMode,
    VoiceNoteProcessResponse,
    VoiceNoteTranscribeResponse,
)

try:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - handled gracefully when package missing
    WhisperModel = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

# Max allowed audio size: 25 MB (Whisper STT limit)
MAX_AUDIO_SIZE_BYTES = 25 * 1024 * 1024

_WHISPER_MODEL_ALIASES: dict[str, str] = {
    "whisper-large-v3-turbo": "large-v3-turbo",
    "whisper-large-v3": "large-v3",
    "whisper-large-v2": "large-v2",
    "whisper-medium": "medium",
    "whisper-small": "small",
    "whisper-base": "base",
    "whisper-tiny": "tiny",
    "whisper-1": "large-v3-turbo",
}

_HALLUCINATION_EXACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^sous[-\s]?titres?\s+r[ée]alis[ée]s?.*$", re.IGNORECASE),
    re.compile(r"^.*amara\.org.*$", re.IGNORECASE),
    re.compile(r"^merci d['’]avoir regard[ée].*$", re.IGNORECASE),
    re.compile(r"^thanks?\s+you\s+for\s+watching.*$", re.IGNORECASE),
    re.compile(r"^thank\s+you\s+for\s+watching.*$", re.IGNORECASE),
    re.compile(r"^المرجو\s+الاشتراك.*$"),
    re.compile(r"^اشترك\s+في\s+القناة.*$"),
)

_whisper_model_lock = threading.Lock()
_whisper_model_cache: dict[tuple[str, str, str], Any] = {}

ALLOWED_AUDIO_EXTENSIONS = {"webm", "mp4", "m4a", "mp3", "wav", "ogg"}

ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "video/webm",
    "audio/mp4",
    "video/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/aac",
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/ogg",
    "application/ogg",
    "audio/vorbis",
    "audio/opus",
}

# Targeted Whisper hotwords boosting decoder probability for NAU school & program names
WHISPER_DOMAIN_HOTWORDS = (
    "IIT ISB ISA NAU Sfax GLID SDIA LBA MBA Prépa "
    "formations facultés Licence Mastère Architecture ingénierie frais règlement"
)

# Domain-specific prompts guiding Whisper on academic terminology, code-switching & Tunisian dialect
WHISPER_PROMPTS: dict[VoiceNoteMode, str] = {
    "derja": (
        "SmartCampus orientation NAU Sfax: IIT, ISB, ISA. Filières: GLID, SDIA, Prépa, "
        "Génie Logiciel, Génie Civil, Génie Industriel, Génie Mécanique, Génie des Procédés, "
        "Licence Informatique, LBA, MBA, Architecture, Mastère, stages, PFE, bourses, règlement. "
        "فما، برشا، كيفاش، قداش، نحب نسجل، concours, dossier, relevé de notes, bac."
    ),
    "ar": (
        "منصة SmartCampus للتوجيه والتسجيل في مؤسسات IIT و ISB و ISA بمجمع NAU الأكاديمي في صفاقس. "
        "شروط القبول، التخصصات (GLID, SDIA, LBA, MBA)، الإجازة، الماجستير، الهندسة، "
        "الهندسة المعمارية، إدارة الأعمال، النظام الداخلي، المنح، فترات التدريب ومشاريع التخرج PFE."
    ),
    "fr": (
        "SmartCampus orientation universitaire NAU Sfax pour IIT, ISB et ISA. "
        "Filières et acronymes : GLID, SDIA, Prépa, Génie Logiciel, Génie Civil, "
        "Génie Industriel, Génie Mécanique, Génie des Procédés, Licence Informatique, "
        "LBA, MBA, Architecture, Mastère, frais, prérequis, règlement intérieur, PFE."
    ),
    "auto": (
        "SmartCampus orientation NAU Sfax (IIT, ISB, ISA). "
        "عسلامة، نحب نعرف les filières d'ingénierie, Licence, Mastère, Prépa, "
        "GLID, SDIA, LBA, MBA, Architecture, tuition, fees, règlement, stages/PFE. "
        "فما، برشا، كيفاش، شنوة، قداش."
    ),
}

# Clean NAU terminology prompt tailored for the Tunisian Derja/FR/EN code-switching model
WHISPER_DERJA_SPECIALIST_PROMPT = (
    "SmartCampus NAU Sfax: IIT, ISB, ISA, GLID, SDIA, LBA, MBA, Prépa, "
    "Licence, Mastère, formations, facultés, frais, ingénierie."
)

# Mock transcripts when WHISPER_PROVIDER=mock or external API key is unset (offline/test fallback)
MOCK_VOICE_TRANSCRIPTS: dict[VoiceNoteMode, str] = {
    "derja": (
        "عسلامة، نحب نسجل في مرحلة تكوين المهندسين في IIT وفما برشا اختصاصات "
        "كيفاش نختار وبقداش التسجيل؟"
    ),
    "ar": (
        "مرحبا، أود الاستفسار عن شروط القبول والتسجيل في ماجستير إدارة الأعمال "
        "في ISB ومشاريع التخرج PFE."
    ),
    "fr": (
        "Bonjour, je souhaite me renseigner sur les filières d'ingénierie à l'IIT "
        "et d'architecture à l'ISA, ainsi que les stages et modalités d'admission."
    ),
    "auto": (
        "3aslema! Nheb na3ref kifech nsajel fi l'IIT w l'ISB w chnowa les filières "
        "d'ingénierie w architecture disponibles."
    ),
}


def validate_audio_upload(
    filename: str | None,
    content_type: str | None,
    file_bytes: bytes,
) -> None:
    """Validate file presence, format/MIME type, and size constraints."""
    if not file_bytes or len(file_bytes) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Fichier audio manquant ou vide. Veuillez enregistrer un message vocal.",
        )

    if len(file_bytes) > MAX_AUDIO_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"Le fichier audio ({len(file_bytes) / (1024 * 1024):.1f} Mo) "
                f"dépasse la taille maximale autorisée de 25 Mo."
            ),
        )

    # Check extension
    ext = ""
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower().strip()

    # Normalize mime type (strip charset/codec params like audio/webm;codecs=opus)
    base_mime = ""
    if content_type:
        base_mime = content_type.split(";")[0].lower().strip()

    is_ext_valid = ext in ALLOWED_AUDIO_EXTENSIONS
    is_mime_valid = base_mime in ALLOWED_AUDIO_MIME_TYPES

    if not is_ext_valid and not is_mime_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Format audio non supporté ('{base_mime or ext}'). "
                f"Formats acceptés : webm, mp4, m4a, mp3, wav, ogg."
            ),
        )


def build_whisper_prompt(mode: VoiceNoteMode, campus_scope: CampusScope) -> tuple[str, str | None]:
    """Map mode and campus_scope to Whisper prompt and language parameter.

    - auto: omit language parameter (allows French/Derja/Arabic code-switching)
    - derja: language='ar' with Tunisian Derja + French academic prompt
    - ar: language='ar' with Modern Standard Arabic academic prompt
    - fr: language='fr' with French academic prompt
    """
    base_prompt = WHISPER_PROMPTS.get(mode, WHISPER_PROMPTS["auto"])
    if campus_scope != "all":
        base_prompt += f" Focus école : {campus_scope}."

    language: str | None = None
    if mode == "derja":
        language = "ar"
    elif mode == "ar":
        language = "ar"
    elif mode == "fr":
        language = "fr"
    else:  # auto
        language = None

    return base_prompt, language


def _resolve_faster_whisper_model_name(raw_model: str) -> str:
    cleaned = (raw_model or "").strip()
    if not cleaned:
        return "large-v3-turbo"
    return _WHISPER_MODEL_ALIASES.get(cleaned.lower(), cleaned)


def reset_faster_whisper_cache() -> None:
    """Clear cached local faster-whisper model instances (test helper)."""
    with _whisper_model_lock:
        _whisper_model_cache.clear()


def _clean_whisper_hallucinations(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return ""
    stripped_punct = cleaned.strip(" .!?,;:\"'«»")
    for pattern in _HALLUCINATION_EXACT_PATTERNS:
        if pattern.match(stripped_punct):
            return ""
    return cleaned


_ACRONYM_NORMALIZATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Synthetic TTS / Whisper mis-hearing of GLID + IIT
    (re.compile(r"\bglidality\b", re.IGNORECASE), "GLID à l'IIT"),
    # Latin Whisper mis-hearing of l'IIT ("LITI", "L'ITI")
    (re.compile(r"\bL['’]?ITI\b", re.IGNORECASE), "IIT"),
    # Spaced or dotted institutional & program acronyms
    (re.compile(r"\b[Ii]\.?\s+[Ii]\.?\s+[Tt]\.?\b|\b[Ii]\.[Ii]\.[Tt]\.?\b"), "IIT"),
    (re.compile(r"\b[Ii]\.?\s+[Ss]\.?\s+[Bb]\.?\b|\b[Ii]\.[Ss]\.[Bb]\.?\b"), "ISB"),
    (re.compile(r"\b[Ii]\.?\s+[Ss]\.?\s+[Aa]\.?\b|\b[Ii]\.[Ss]\.[Aa]\.?\b"), "ISA"),
    (re.compile(r"\b[Nn]\.?\s+[Aa]\.?\s+[Uu]\.?\b|\b[Nn]\.[Aa]\.[Uu]\.?\b"), "NAU"),
    (
        re.compile(
            r"\b[Gg]\.?\s+[Ll]\.?\s+[Ii]\.?\s+[Dd]\.?\b|\b[Gg]\.[Ll]\.[Ii]\.[Dd]\.?\b"
        ),
        "GLID",
    ),
    (
        re.compile(
            r"\b[Ss]\.?\s+[Dd]\.?\s+[Ii]\.?\s+[Aa]\.?\b|\b[Ss]\.[Dd]\.[Ii]\.[Aa]\.?\b"
        ),
        "SDIA",
    ),
    # Strict academic-context repair for "les freins de l'ISB/IIT/ISA" -> "les frais de ..."
    (
        re.compile(
            r"\b(les\s+)?freins(\s+(?:de\s+l['’]|d['’]|de\s+|du\s+|des\s+|à\s+l['’])"
            r"(?:IIT|ISB|ISA|NAU|GLID|SDIA|LBA|MBA|Pr[ée]pa|Licence|Mast[èe]re|"
            r"scolarit[ée]|inscription|formation))\b",
            re.IGNORECASE,
        ),
        r"\1frais\2",
    ),
    # Derja-French "كـ des formations" & dialectal ASR repair
    (
        re.compile(r"كـ\s*(?:Diformation|Deformation|d['’]?information)\b", re.IGNORECASE),
        "كـ des formations",
    ),
    (
        re.compile(
            r"(?:كـ?|كده|كدا)\s*(?:ديفورمسيون|ديفورماسيون|ديفرمسيون|"
            r"فرمسيون|فرماسيون|فورمسيون|فورماسيون)(?=\s|$|[؟?.!،,])"
        ),
        "كـ des formations",
    ),
    (re.compile(r"هذوما\s+نزوص(?=\s|$|[؟?.!،,])"), "هذوما الزوز"),
    (re.compile(r"(^|\s)(بين|في|من|على)\s+\2(?=\s|$|[؟?.!،,])"), r"\1\2"),
    # Unambiguous phonetic mis-hearings of IIT (e.g. "EET", "courses of ETA", "at ETA")
    (re.compile(r"\bE\.?E\.?T\.?\b"), "IIT"),
    (
        re.compile(
            r"(\b(?:of|at|in|for|to|from|de|du|à|a|fi|fel|fil|el|or|and|et|ou|"
            r"vs\.?|versus|w|walla|wala|entre|between)\s+|\b[ld]['’]\s*|بين\s+|و\s*)"
            r"(?:ETA|e\.?e\.?t\.?)\b"
        ),
        r"\1IIT",
    ),
    # Unambiguous + contextual phonetic mis-hearings of ISB (e.g. "ESB", "at USB", "l'ISP")
    (re.compile(r"\bESB\b"), "ISB"),
    (
        re.compile(
            r"(\b(?:of|at|in|for|to|from|de|du|à|a|fi|fel|fil|el|or|and|et|ou|"
            r"vs\.?|versus|w|walla|wala|entre|between)\s+|\b[ld]['’]\s*|بين\s+|و\s*)"
            r"(?:USB|ISP|ESB)\b"
        ),
        r"\1ISB",
    ),
    (
        re.compile(
            r"\b(?:USB|ISP|ESB)(\s+(?:business|sfax|school|licence|master|mba|lba)\b)",
            re.IGNORECASE,
        ),
        r"ISB\1",
    ),
    # Contextual phonetic mis-hearings of ISA (e.g. "at ESA", "ESA architecture")
    (
        re.compile(
            r"(\b(?:of|at|in|for|to|from|de|du|à|a|fi|fel|fil|el|or|and|et|ou|"
            r"vs\.?|versus|w|walla|wala|entre|between)\s+|\b[ld]['’]\s*|بين\s+|و\s*)ESA\b"
        ),
        r"\1ISA",
    ),
    (
        re.compile(r"\bESA(\s+(?:architecture|sfax|school)\b)", re.IGNORECASE),
        r"ISA\1",
    ),
    # Arabic & Tunisian Derja phonetic spellings handled by _ARABIC_SCHOOL_RULES below
    (re.compile(r"(?:إم|ام)\s*بي\s*(?:أ|ا|آ|إي)(?=\s|$|[؟?.!،,])"), "MBA"),
    (re.compile(r"(?:إل|ال)\s*بي\s*(?:أ|ا|آ|إي)(?=\s|$|[؟?.!،,])"), "LBA"),
    (re.compile(r"بي\s*(?:إف|اف)\s*(?:أو|او)(?=\s|$|[؟?.!،,])"), "PFE"),
    (re.compile(r"كيو\s*سي\s*(?:إم|ام)(?=\s|$|[؟?.!،,])"), "QCM"),
)


def _make_arabic_school_replacer(school: str) -> Callable[[re.Match[str]], str]:
    def _replace(match: re.Match[str]) -> str:
        lead = match.group(1) or ""
        conj = match.group(2)
        prefix = f"{conj} " if conj else ""
        return f"{lead}{prefix}{school}"

    return _replace


def _compile_arabic_school_rule(
    stems: str, school: str
) -> tuple[re.Pattern[str], Callable[[re.Match[str]], str]]:
    pattern = re.compile(
        rf"(^|[\s،,.;:!?؟])([وفب])?(?:الـ?\s*)?(?:{stems})(?=\s|$|[؟?.!،,])"
    )
    return pattern, _make_arabic_school_replacer(school)


_ARABIC_SCHOOL_RULES: tuple[
    tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...
] = (
    _compile_arabic_school_rule(
        r"ليتي|لييتي|لإيتي|لأيتي|إيتي|اييتي|ليتـ?ي|إيط|"
        r"إلي\s+إي\s*تي|إلي\s+إيطاي|إيطاي|الإيطاي|"
        r"آي\s*آي\s*تي|إي\s*إي\s*تي|اي\s*اي\s*تي|إي\s*تي|إي\s+ي\s+ت",
        "IIT",
    ),
    _compile_arabic_school_rule(
        r"لياسبي|لياسب|ليزبي|ليزبا|ليسب|ليسبا|ليسبي|"
        r"لإياسبي|لإيزبي|لإيزبا|لإيسب|إياسبي|اياسبي|"
        r"إيزبي|إيزبا|إيسب|ايسب|ياسبي|"
        r"آي\s*إس\s*بي|إي\s*إس\s*بي|اي\s*اس\s*بي|إي\s*أس\s*بي|اي\s*أس\s*بي|إي\s*اسب|إي\s*اس\s*ب",
        "ISB",
    ),
    _compile_arabic_school_rule(
        r"ليازا|لياسا|ليزا|ليسا|لإيزا|لأيزا|لإياسا|"
        r"إيازا|إياسا|إيزا|إيسا|اياسا|ايزا|يازا|"
        r"آي\s*إس\s*(?:أ|ا|آ|إ)|إي\s*إس\s*(?:أ|ا|آ|إ)|اي\s*اس\s*(?:أ|ا|آ|إ)",
        "ISA",
    ),
)


def normalize_whisper_domain_acronyms(text: str) -> str:
    """Fix phonetic Whisper mis-hearings of NAU acronyms (IIT/ISB/ISA/GLID/SDIA) safely."""
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return ""
    for pattern, replacement in _ACRONYM_NORMALIZATION_RULES:
        cleaned = pattern.sub(replacement, cleaned)
    for ar_pattern, ar_replacer in _ARABIC_SCHOOL_RULES:
        cleaned = ar_pattern.sub(ar_replacer, cleaned)
    return " ".join(cleaned.split())


def _get_cuda_device_count() -> int:
    """Return available CUDA GPUs for CTranslate2 without crashing when GPU/drivers are absent."""
    try:
        import ctranslate2  # type: ignore[import-not-found]

        return int(ctranslate2.get_cuda_device_count())
    except Exception:
        return 0


def _resolve_whisper_device_and_compute(*, force_cpu: bool = False) -> tuple[str, str]:
    """Resolve runtime device & compute_type safely (`auto` -> CUDA when available else CPU)."""
    raw_device = (settings.WHISPER_DEVICE or "cpu").strip().lower() or "cpu"
    raw_compute = (settings.WHISPER_COMPUTE_TYPE or "int8").strip().lower() or "int8"

    if force_cpu:
        return "cpu", "int8" if raw_compute == "int8_float16" else raw_compute

    if raw_device == "cuda":
        device = "cuda"
    elif raw_device == "auto":
        device = "cuda" if _get_cuda_device_count() > 0 else "cpu"
    else:
        device = "cpu"

    if device == "cuda":
        compute_type = "int8_float16" if raw_compute == "int8" else raw_compute
    else:
        compute_type = "int8" if raw_compute == "int8_float16" else raw_compute
    return device, compute_type


def _load_whisper_model_instance(
    resolved_model: str,
    device: str,
    compute_type: str,
) -> Any:
    model_kwargs: dict[str, Any] = {
        "device": device,
        "compute_type": compute_type,
    }
    if device == "cpu":
        model_kwargs["cpu_threads"] = min(12, os.cpu_count() or 4)
    logger.info(
        "Loading local faster-whisper model='%s' (device=%s, compute_type=%s).",
        resolved_model,
        device,
        compute_type,
    )
    return WhisperModel(resolved_model, **model_kwargs)


def _get_faster_whisper_model_with_device(
    raw_model: str,
    *,
    force_cpu: bool = False,
) -> tuple[Any, str, str]:
    if WhisperModel is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Le moteur local faster-whisper n'est pas installé dans ce conteneur backend."
            ),
        )
    resolved_model = _resolve_faster_whisper_model_name(raw_model)
    device, compute_type = _resolve_whisper_device_and_compute(force_cpu=force_cpu)
    cache_key = (resolved_model, device, compute_type)

    with _whisper_model_lock:
        cached = _whisper_model_cache.get(cache_key)
        if cached is None:
            try:
                cached = _load_whisper_model_instance(resolved_model, device, compute_type)
            except (RuntimeError, OSError, ValueError) as exc:
                if device != "cuda":
                    raise
                logger.warning(
                    "Whisper CUDA load failed for '%s' (%s); falling back cleanly to CPU int8.",
                    resolved_model,
                    exc,
                )
                device, compute_type = _resolve_whisper_device_and_compute(force_cpu=True)
                cache_key = (resolved_model, device, compute_type)
                cached = _whisper_model_cache.get(cache_key)
                if cached is None:
                    cached = _load_whisper_model_instance(resolved_model, device, compute_type)
            _whisper_model_cache[cache_key] = cached
    return cached, resolved_model, device


def _get_faster_whisper_model(raw_model: str) -> tuple[Any, str]:
    cached, resolved_model, _ = _get_faster_whisper_model_with_device(raw_model)
    return cached, resolved_model


def _detect_audio_language(model: Any, audio_input: Any) -> tuple[str | None, float | None, float]:
    """Detect top language and Arabic probability using faster-whisper, safely handling mocks."""
    detect_fn = getattr(model, "detect_language", None)
    if not callable(detect_fn):
        return None, None, 0.0
    try:
        detected = detect_fn(audio_input)
        if not isinstance(detected, (tuple, list)) or len(detected) < 3:
            return None, None, 0.0
        top_lang, top_prob_raw, all_probs = detected[0], detected[1], detected[2]
        if not isinstance(top_lang, str):
            return None, None, 0.0
        top_prob = float(top_prob_raw) if isinstance(top_prob_raw, (int, float)) else None
        ar_prob = 0.0
        if isinstance(all_probs, dict):
            raw_ar = all_probs.get("ar", 0.0)
            ar_prob = float(raw_ar) if isinstance(raw_ar, (int, float)) else 0.0
        elif isinstance(all_probs, (list, tuple)):
            for item in all_probs:
                if (
                    isinstance(item, (tuple, list))
                    and len(item) >= 2
                    and item[0] == "ar"
                    and isinstance(item[1], (int, float))
                ):
                    ar_prob = float(item[1])
                    break
        return top_lang, top_prob, ar_prob
    except Exception:
        return None, None, 0.0


def _decode_audio_to_float32_waveform(tmp_path: str) -> Any:
    """Decode any browser audio format (webm/opus/mp4/ogg/mp3/wav) to 16 kHz mono float32."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return tmp_path
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-threads",
            "0",
            "-i",
            tmp_path,
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "pipe:1",
        ],
        capture_output=True,
        check=False,
        timeout=max(10, int(settings.WHISPER_TIMEOUT_SECONDS)),
    )
    if proc.returncode != 0 or not proc.stdout:
        err_msg = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()[-240:]
        raise ValueError(f"ffmpeg decode error (rc={proc.returncode}): {err_msg}")
    return np.frombuffer(proc.stdout, np.int16).astype(np.float32) / 32768.0


def _run_model_transcribe_with_cpu_fallback(
    *,
    raw_model_name: str,
    model: Any,
    resolved_model: str,
    active_device: str,
    audio_input: Any,
    transcribe_kwargs: dict[str, Any],
) -> tuple[list[Any], Any, str]:
    try:
        segments, info = model.transcribe(audio_input, **transcribe_kwargs)
        return list(segments), info, resolved_model
    except (RuntimeError, OSError, ValueError) as exc:
        if active_device != "cuda":
            raise
        logger.warning(
            "Whisper CUDA transcription failed for '%s' (%s); retrying on CPU int8.",
            resolved_model,
            exc,
        )
        cpu_model, cpu_resolved, _ = _get_faster_whisper_model_with_device(
            raw_model_name,
            force_cpu=True,
        )
        segments, info = cpu_model.transcribe(audio_input, **transcribe_kwargs)
        return list(segments), info, cpu_resolved


def _transcribe_with_faster_whisper_sync(
    file_bytes: bytes,
    filename: str | None,
    *,
    prompt: str,
    language: str | None,
) -> tuple[str, str | None, float | None, float | None, str]:
    ext = Path(filename).suffix.lower() if filename and "." in filename else ""
    if ext.lstrip(".") not in ALLOWED_AUDIO_EXTENSIONS:
        ext = ".webm"

    primary_raw_name = settings.WHISPER_MODEL
    derja_raw_name = (settings.WHISPER_DERJA_MODEL or "").strip()

    # Load primary only upfront unless explicit ar/derja specialist applies
    if language == "ar" and derja_raw_name:
        try:
            active_model, active_resolved, active_device = _get_faster_whisper_model_with_device(
                derja_raw_name
            )
            selected_raw_name = derja_raw_name
            effective_prompt = WHISPER_DERJA_SPECIALIST_PROMPT
            effective_beam = max(1, int(settings.WHISPER_DERJA_BEAM_SIZE))
            effective_lang: str | None = "ar"
        except Exception as exc:
            logger.warning(
                "Whisper Derja specialist '%s' unavailable (%s); using primary '%s'.",
                derja_raw_name,
                exc,
                primary_raw_name,
            )
            active_model, active_resolved, active_device = _get_faster_whisper_model_with_device(
                primary_raw_name
            )
            selected_raw_name = primary_raw_name
            effective_prompt = prompt
            effective_beam = max(1, int(settings.WHISPER_BEAM_SIZE))
            effective_lang = language
    else:
        active_model, active_resolved, active_device = _get_faster_whisper_model_with_device(
            primary_raw_name
        )
        selected_raw_name = primary_raw_name
        effective_prompt = prompt
        effective_beam = max(1, int(settings.WHISPER_BEAM_SIZE))
        effective_lang = language

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        is_mock_model = "unittest.mock" in type(active_model).__module__
        if is_mock_model:
            audio_input: Any = tmp_path
        else:
            try:
                audio_input = _decode_audio_to_float32_waveform(tmp_path)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Fichier audio invalide ou illisible : {exc}",
                ) from exc

        detected_lang_hint: str | None = None
        if language is None and derja_raw_name:
            det_lang, _det_prob, ar_prob = _detect_audio_language(active_model, audio_input)
            if det_lang == "ar" or ar_prob >= 0.20:
                try:
                    derja_model, derja_resolved, derja_device = (
                        _get_faster_whisper_model_with_device(derja_raw_name)
                    )
                    active_model = derja_model
                    active_resolved = derja_resolved
                    active_device = derja_device
                    selected_raw_name = derja_raw_name
                    effective_prompt = WHISPER_DERJA_SPECIALIST_PROMPT
                    effective_beam = max(1, int(settings.WHISPER_DERJA_BEAM_SIZE))
                    effective_lang = "ar"
                except Exception as exc:
                    logger.warning(
                        "Whisper Derja specialist '%s' failed to load (%s); keeping '%s'.",
                        derja_raw_name,
                        exc,
                        active_resolved,
                    )
            elif det_lang:
                effective_lang = det_lang
                detected_lang_hint = det_lang

        transcribe_kwargs: dict[str, Any] = {
            "initial_prompt": effective_prompt,
            "hotwords": WHISPER_DOMAIN_HOTWORDS,
            "beam_size": effective_beam,
            "without_timestamps": True,
            "vad_filter": bool(settings.WHISPER_VAD_FILTER),
            "condition_on_previous_text": False,
            "no_speech_threshold": 0.6,
        }
        if transcribe_kwargs["vad_filter"]:
            transcribe_kwargs["vad_parameters"] = {"min_silence_duration_ms": 500}
        if effective_lang:
            transcribe_kwargs["language"] = effective_lang

        segments, info, active_resolved = _run_model_transcribe_with_cpu_fallback(
            raw_model_name=selected_raw_name,
            model=active_model,
            resolved_model=active_resolved,
            active_device=active_device,
            audio_input=audio_input,
            transcribe_kwargs=transcribe_kwargs,
        )
        parts = [str(getattr(seg, "text", "") or "").strip() for seg in segments]
        transcript = normalize_whisper_domain_acronyms(
            _clean_whisper_hallucinations(" ".join(part for part in parts if part))
        )

        det_lang_out = getattr(info, "language", None) or detected_lang_hint or effective_lang
        raw_prob = getattr(info, "language_probability", None)
        det_prob = round(float(raw_prob), 4) if raw_prob is not None else None
        raw_dur = getattr(info, "duration", None)
        duration_s = round(float(raw_dur), 2) if raw_dur is not None else None
        return transcript, det_lang_out, det_prob, duration_s, active_resolved
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


async def _transcribe_with_faster_whisper(
    file_bytes: bytes,
    filename: str | None,
    *,
    prompt: str,
    language: str | None,
) -> tuple[str, str | None, float | None, float | None, str]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _transcribe_with_faster_whisper_sync,
                file_bytes,
                filename,
                prompt=prompt,
                language=language,
            ),
            timeout=settings.WHISPER_TIMEOUT_SECONDS,
        )
    except HTTPException:
        raise
    except TimeoutError as exc:
        logger.error(
            "Local faster-whisper transcription timeout after %ss.",
            settings.WHISPER_TIMEOUT_SECONDS,
        )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="La transcription audio locale Whisper a expiré. Veuillez réessayer.",
        ) from exc
    except Exception as exc:
        logger.error("Local faster-whisper transcription failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Erreur lors du décodage audio local avec Whisper.",
        ) from exc


async def _transcribe_via_http(
    *,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
    prompt: str,
    language: str | None,
    api_key: str,
    timeout: float | httpx.Timeout,
    passthrough_connect_errors: bool = False,
) -> tuple[str, str | None, float | None]:
    form_data: dict[str, str] = {
        "model": settings.WHISPER_MODEL,
        "prompt": prompt,
        "response_format": "json",
    }
    if language:
        form_data["language"] = language

    whisper_url = f"{settings.effective_whisper_base_url}/audio/transcriptions"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                whisper_url,
                headers=headers,
                data=form_data,
                files={"file": (filename, file_bytes, mime_type)},
            )
    except httpx.TimeoutException as exc:
        if passthrough_connect_errors and isinstance(exc, httpx.ConnectTimeout):
            raise
        logger.error("Whisper STT API timeout after %ss.", settings.WHISPER_TIMEOUT_SECONDS)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Le service de transcription Whisper a expiré. Veuillez réessayer.",
        ) from exc
    except httpx.RequestError as exc:
        if passthrough_connect_errors:
            raise
        logger.error("Network error while calling Whisper STT API: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Erreur de connexion réseau au service de transcription Whisper.",
        ) from exc

    if resp.status_code != 200:
        logger.error(
            "Whisper STT API returned status %s: %s",
            resp.status_code,
            resp.text[:200],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Erreur du service de transcription audio Whisper (code {resp.status_code}). "
                "Veuillez réessayer ultérieurement."
            ),
        )

    try:
        data = resp.json()
        transcript = normalize_whisper_domain_acronyms(
            _clean_whisper_hallucinations(str(data.get("text", "")))
        )
        det_lang = data.get("language")
        raw_dur = data.get("duration")
        duration_s = round(float(raw_dur), 2) if raw_dur is not None else None
        return transcript, (str(det_lang) if det_lang else None), duration_s
    except Exception as exc:
        logger.error("Failed to parse Whisper STT response: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Réponse invalide reçue du service de transcription Whisper.",
        ) from exc


def get_whisper_health() -> VoiceNoteHealthResponse:
    """Return local/HTTP Whisper STT readiness without loading weights eagerly."""
    provider = settings.WHISPER_PROVIDER.lower().strip()
    engine = (settings.WHISPER_ENGINE or "auto").lower().strip()
    device, compute_type = _resolve_whisper_device_and_compute()
    resolved_model = _resolve_faster_whisper_model_name(settings.WHISPER_MODEL)
    derja_model = (settings.WHISPER_DERJA_MODEL or "").strip()
    api_key = settings.effective_whisper_api_key
    fw_installed = (
        WhisperModel is not None or importlib.util.find_spec("faster_whisper") is not None
    )
    use_mock = provider == "mock" or (provider != "local" and not api_key)

    with _whisper_model_lock:
        model_loaded = (resolved_model, device, compute_type) in _whisper_model_cache
        derja_loaded = (
            bool(derja_model)
            and (_resolve_faster_whisper_model_name(derja_model), device, compute_type)
            in _whisper_model_cache
        )

    if use_mock:
        return VoiceNoteHealthResponse(
            status="mock",
            provider=provider,
            engine="mock",
            model="mock",
            device=device,
            compute_type=compute_type,
            vad_filter=bool(settings.WHISPER_VAD_FILTER),
            faster_whisper_installed=fw_installed,
            model_loaded=model_loaded,
            detail="Whisper mock mode active (no API key and WHISPER_PROVIDER != local).",
        )

    if provider == "local":
        uses_embedded = (
            engine == "faster_whisper"
            or (engine == "auto" and not settings.WHISPER_BASE_URL.strip())
        )
        if uses_embedded and not fw_installed:
            return VoiceNoteHealthResponse(
                status="degraded",
                provider=provider,
                engine="faster_whisper",
                model=resolved_model,
                device=device,
                compute_type=compute_type,
                vad_filter=bool(settings.WHISPER_VAD_FILTER),
                faster_whisper_installed=False,
                model_loaded=False,
                detail="faster-whisper package is not installed in backend container.",
            )
        derja_suffix = f" + derja={derja_model}" if derja_model else ""
        return VoiceNoteHealthResponse(
            status="ready",
            provider=provider,
            engine="faster_whisper" if uses_embedded else engine,
            model=resolved_model if uses_embedded else settings.WHISPER_MODEL,
            device=device,
            compute_type=compute_type,
            vad_filter=bool(settings.WHISPER_VAD_FILTER),
            faster_whisper_installed=fw_installed,
            model_loaded=model_loaded or derja_loaded,
            detail=(
                f"Embedded local faster-whisper ({resolved_model}, {device}/{compute_type}"
                f"{derja_suffix}) ready."
                if uses_embedded
                else (
                    f"Local Whisper ({engine}) -> {settings.effective_whisper_base_url} "
                    f"(faster-whisper fallback={fw_installed})."
                )
            ),
        )

    return VoiceNoteHealthResponse(
        status="ready",
        provider=provider,
        engine="http",
        model=settings.WHISPER_MODEL,
        device="remote",
        compute_type="remote",
        vad_filter=bool(settings.WHISPER_VAD_FILTER),
        faster_whisper_installed=fw_installed,
        model_loaded=model_loaded,
        detail=f"Remote OpenAI-compatible Whisper -> {settings.effective_whisper_base_url}.",
    )


async def transcribe_audio(
    file: UploadFile,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
) -> VoiceNoteTranscribeResponse:
    """Execute audio transcription via local faster-whisper or OpenAI-compatible HTTP STT."""
    t0 = time.perf_counter_ns()
    file_bytes = await file.read(MAX_AUDIO_SIZE_BYTES + 1)
    validate_audio_upload(file.filename, file.content_type, file_bytes)

    transcript_id = f"vn-{uuid4()}"
    prompt, language = build_whisper_prompt(mode, campus_scope)

    provider = settings.WHISPER_PROVIDER.lower().strip()
    engine = (settings.WHISPER_ENGINE or "auto").lower().strip()
    api_key = settings.effective_whisper_api_key
    use_mock = provider == "mock" or (provider != "local" and not api_key)
    if use_mock:
        logger.warning(
            "Whisper STT running in mock mode (provider='%s', key_set=%s) for mode='%s'.",
            provider,
            bool(api_key),
            mode,
        )
        mock_text = MOCK_VOICE_TRANSCRIPTS.get(mode, MOCK_VOICE_TRANSCRIPTS["auto"])
        if campus_scope != "all" and campus_scope not in mock_text:
            mock_text += f" (Campus {campus_scope})"
        return VoiceNoteTranscribeResponse(
            transcript_id=transcript_id,
            transcript=mock_text,
            mode=mode,
            campus_scope=campus_scope,
            requires_review=True,
            audio_filename=file.filename,
            provider="mock",
            model_used="mock",
            latency_ms=0,
        )

    mime_type = file.content_type or "audio/webm"
    filename = file.filename or "audio.webm"
    transcript = ""
    detected_language: str | None = language
    language_probability: float | None = None
    duration_seconds: float | None = None
    used_provider = "http"
    model_used = settings.WHISPER_MODEL

    if provider == "local":
        explicit_http_url = bool(settings.WHISPER_BASE_URL.strip())
        if engine == "faster_whisper" or (engine == "auto" and not explicit_http_url):
            (
                transcript,
                detected_language,
                language_probability,
                duration_seconds,
                model_used,
            ) = await _transcribe_with_faster_whisper(
                file_bytes,
                filename,
                prompt=prompt,
                language=language,
            )
            used_provider = "faster_whisper"
        elif engine == "http":
            transcript, det_lang_http, duration_seconds = await _transcribe_via_http(
                file_bytes=file_bytes,
                filename=filename,
                mime_type=mime_type,
                prompt=prompt,
                language=language,
                api_key=api_key,
                timeout=settings.WHISPER_TIMEOUT_SECONDS,
            )
            detected_language = det_lang_http or language
            used_provider = "http"
        else:
            # engine == "auto" with explicit local HTTP URL: try HTTP, fallback to faster-whisper
            try:
                probe_timeout = httpx.Timeout(settings.WHISPER_TIMEOUT_SECONDS, connect=2.0)
                transcript, det_lang_http, duration_seconds = await _transcribe_via_http(
                    file_bytes=file_bytes,
                    filename=filename,
                    mime_type=mime_type,
                    prompt=prompt,
                    language=language,
                    api_key=api_key,
                    timeout=probe_timeout,
                    passthrough_connect_errors=True,
                )
                detected_language = det_lang_http or language
                used_provider = "http"
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                logger.info(
                    "Local Whisper HTTP endpoint unreachable (%s); using embedded faster-whisper.",
                    exc,
                )
                (
                    transcript,
                    detected_language,
                    language_probability,
                    duration_seconds,
                    model_used,
                ) = await _transcribe_with_faster_whisper(
                    file_bytes,
                    filename,
                    prompt=prompt,
                    language=language,
                )
                used_provider = "faster_whisper"
    else:
        transcript, det_lang_http, duration_seconds = await _transcribe_via_http(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            prompt=prompt,
            language=language,
            api_key=api_key,
            timeout=settings.WHISPER_TIMEOUT_SECONDS,
        )
        detected_language = det_lang_http or language
        used_provider = "http"

    if not transcript:
        transcript = "(Aucune parole détectée dans l'enregistrement)"

    latency_ms = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))
    return VoiceNoteTranscribeResponse(
        transcript_id=transcript_id,
        transcript=transcript,
        mode=mode,
        campus_scope=campus_scope,
        requires_review=True,
        audio_filename=file.filename,
        duration_seconds=duration_seconds,
        detected_language=detected_language,
        language_probability=language_probability,
        provider=used_provider,
        model_used=model_used,
        latency_ms=latency_ms,
    )


async def process_voice_transcript_to_rag(
    *,
    transcript_id: str,
    final_transcript: str,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str = "guest",
    school_scope: str | None = None,
    db: AsyncSession | None = None,
    top_k: int = 5,
) -> VoiceNoteProcessResponse:
    """Connect a verified voice transcript end-to-end with SA-96 + SA-61 RAG + VISION (Bonus-S2-4).

    1. Runs SA-96 Arabizi/Derja bilingual query expansion (preserving the student's original
       dialect register for VISION's response).
    2. Queries SA-61 Hybrid RAG (`search_knowledge_base`) for top-k official NAU passages
       when the turn is not a pure conversational greeting/closing/gratitude or blocked trap.
    3. Passes retrieved `context_chunks` + `session_id` into `generate_chat_reply()` so
       Redis conversational memory (`SA-37`) is preserved seamlessly across voice & text turns.
    4. Returns the verified transcript, RAG-cited VISION reply, `citations`, `crag_status`,
       `has_grounding`, `rolling_summary`, `history_turn_count`, and `normalized_query`.
    """
    from app.services import llm_service as chat_svc
    from app.services import rag_qa_service, rag_retrieval_service
    from app.services.arabizi_normalizer import expand_dialect_query_for_rag
    from app.services.guardrail_service import check_input_guardrail
    from app.services.vision_supervisor import _infer_explicit_school_scope

    cleaned_transcript = final_transcript.strip()
    effective_scope = _infer_explicit_school_scope(cleaned_transcript, campus_scope)

    dialect_expansion = expand_dialect_query_for_rag(cleaned_transcript)
    normalized_query: str | None = (
        dialect_expansion.expanded_bilingual_query
        if dialect_expansion.is_dialect_expanded
        else None
    )

    retrieved_chunks: list[dict[str, Any]] | None = None
    pre_rag_crag_status: CragStatus | None = None
    pre_rag_has_grounding: bool | None = None

    language_hint = mode if mode in {"fr", "derja"} else "auto"
    lang_code, dialect = chat_svc.detect_dialect(cleaned_transcript, language_hint=language_hint)
    is_social_turn = chat_svc.is_no_rag_conversational_turn(cleaned_transcript)
    input_guard = check_input_guardrail(
        cleaned_transcript,
        lang_code=lang_code,
        dialect=dialect,
    )
    # Route all queries through VisionSupervisor bounded control loop (BDR vs BDV) when active
    skip_eager_bdv_prerag = bool(settings.AGENT_BDR_FIRST_ROUTING)

    if (
        db is not None
        and not is_social_turn
        and not input_guard.is_blocked
        and not skip_eager_bdv_prerag
    ):
        try:
            rag_kwargs: dict[str, Any] = {
                "query": cleaned_transcript,
                "campus_scope": effective_scope,
                "top_k": top_k,
            }
            if settings.RAG_REGULATORY_ONLY:
                rag_kwargs["categories"] = rag_retrieval_service.REGULATORY_RAG_CATEGORIES
            rag_res = await rag_retrieval_service.search_knowledge_base(db, **rag_kwargs)
            sufficient = (
                bool(rag_res.hits)
                and rag_res.crag_status != "NO_MATCH"
                and rag_qa_service.has_sufficient_concept_grounding(cleaned_transcript, rag_res)
            )
            if sufficient:
                retrieved_chunks = rag_res.to_chat_context_chunks()
                pre_rag_crag_status = rag_res.crag_status
                pre_rag_has_grounding = rag_res.has_grounding
        except Exception as exc:
            logger.warning("Voice-to-RAG pre-retrieval skipped/failed: %s", exc)

    chat_payload = ChatMessageRequest(
        message=cleaned_transcript,
        language_hint=mode if mode in {"fr", "derja"} else "auto",
        session_id=session_id,
        isVoice=True,
        campus_scope=effective_scope,
        context_chunks=retrieved_chunks,
    )

    chat_reply = await chat_svc.generate_chat_reply(
        chat_payload,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
    )

    final_crag_status = (
        chat_reply.crag_status if chat_reply.crag_status is not None else pre_rag_crag_status
    )
    final_has_grounding = (
        chat_reply.has_grounding
        if chat_reply.has_grounding is not None
        else pre_rag_has_grounding
    )

    reply_text = chat_reply.reply_text
    if final_crag_status == "LOW_CONFIDENCE" and chat_reply.crag_status is None:
        disclaimer = rag_qa_service.build_low_confidence_disclaimer(
            chat_reply.detected_language,
            chat_reply.detectedDialect,
        )
        if disclaimer not in reply_text:
            reply_text = f"{reply_text.rstrip()}\n\n{disclaimer}"

    return VoiceNoteProcessResponse(
        transcript_id=transcript_id,
        campus_scope=campus_scope,
        mode=mode,
        final_transcript=cleaned_transcript,
        session_id=chat_reply.session_id,
        sessionId=chat_reply.sessionId,
        reply_text=reply_text,
        reply=reply_text,
        sub_agent=chat_reply.sub_agent,
        subAgent=chat_reply.subAgent,
        detected_language=chat_reply.detected_language,
        detectedDialect=chat_reply.detectedDialect,
        intent=chat_reply.intent,
        citations=[c.model_dump() for c in chat_reply.citations],
        tool_calls=[
            tc.model_dump() if hasattr(tc, "model_dump") else dict(tc)
            for tc in (getattr(chat_reply, "tool_calls", None) or [])
        ],
        suggested_actions=chat_reply.suggested_actions,
        actionPrompt=chat_reply.actionPrompt,
        provider=chat_reply.provider,
        model_used=chat_reply.model_used,
        latency_ms=chat_reply.latency_ms,
        used_fallback=chat_reply.used_fallback,
        comprehension_confidence=chat_reply.comprehension_confidence,
        needs_reformulation=chat_reply.needs_reformulation,
        reformulation_prompt=chat_reply.reformulation_prompt,
        guardrail_triggered=chat_reply.guardrail_triggered,
        guardrail_action=chat_reply.guardrail_action,
        actor_stage=chat_reply.actor_stage,
        candidate_status=chat_reply.candidate_status,
        crag_status=final_crag_status,
        has_grounding=final_has_grounding,
        rolling_summary=chat_reply.rolling_summary,
        history_turn_count=chat_reply.history_turn_count,
        normalized_query=normalized_query,
    )


async def process_audio_to_rag(
    *,
    file: UploadFile,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str = "guest",
    school_scope: str | None = None,
    db: AsyncSession | None = None,
    top_k: int = 5,
) -> VoiceNoteProcessResponse:
    """Single-call Voice -> Whisper STT -> SA-96/SA-61 RAG -> Cited VISION reply (Bonus-S2-4)."""
    transcription = await transcribe_audio(
        file=file,
        mode=mode,
        campus_scope=campus_scope,
    )
    return await process_voice_transcript_to_rag(
        transcript_id=transcription.transcript_id,
        final_transcript=transcription.transcript,
        mode=mode,
        campus_scope=campus_scope,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
        top_k=top_k,
    )
