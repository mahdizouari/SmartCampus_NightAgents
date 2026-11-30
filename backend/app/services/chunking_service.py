"""Semantic & Recursive Text Chunking Service for SmartCampus AI RAG Pipeline.

Splits extracted academic documents (IIT, ISB, ISA brochures, curriculum guides,
admission regulations, and FAQs) into coherent, self-contained chunks (~400-600
tokens with ~10-15% overlap) ready for dense embedding (`BAAI/bge-m3`, 1024d)
and hybrid pgvector + BM25 storage in `knowledge.chunks`.

Key features:
- Heading-aware, paragraph-aware, table-aware, and prerequisite-rule-aware splitting
  (never cutting a table row or prerequisite rule in half).
- Contextual header prefixing on every chunk:
  ``[École: IIT | Document: Brochure 2026 | Section: Cycle Ingénieur GLID]``
- Preserves page numbers (from SA-52 ``ExtractedPage`` / ``ExtractionResult``),
  section headings, and detected program codes (e.g. ``GLID``, ``SDIA``, ``ARSI``).
- Multilingual token estimation calibrated for French, Arabic/Derja, and English.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.services.document_extractor_service import ExtractedPage, ExtractionResult

# ---------------------------------------------------------------------------
# Defaults & Constants (aligned with core.document_sync_jobs & SA-14 / SA-56)
# ---------------------------------------------------------------------------

DEFAULT_CHUNK_SIZE = 512
DEFAULT_CHUNK_OVERLAP = 64
DEFAULT_MIN_CHUNK_TOKENS = 40
MAX_SECTION_REF_LENGTH = 100

_SCHOOL_DISPLAY_LABELS: dict[str, str] = {
    "iit": "IIT",
    "isb": "ISB",
    "isa": "ISA",
    "nau_common": "NAU",
    "nau": "NAU",
}

# Known academic program acronyms across IIT, ISB, and ISA
KNOWN_PROGRAM_CODES: frozenset[str] = frozenset(
    {
        "GLID",
        "SDIA",
        "ARSI",
        "GIND",
        "GEE",
        "GC",
        "GP",
        "BI",
        "DSI",
        "RSI",
        "IOT",
        "GL",
        "IA",
        "LFIG",
        "BBA",
        "MBA",
        "FIN",
        "MGT",
        "MKT",
        "ARCH",
    }
)

# Regex patterns for structural parsing
_MD_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_SETEXT_UNDERLINE_RE = re.compile(r"^(={3,}|-{3,})$")
_NUMBERED_HEADING_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?|[IVXLCDM]+\.)\s+[A-ZÀ-Ÿ\u0600-\u06FF].{2,95}$"
)
_SECTION_KEYWORD_RE = re.compile(
    r"^(?:Chapitre|Section|Article|Titre|Filière|Programme|Cycle|Conditions|"
    r"Frais|Admission|Prérequis|Objectifs|Débouchés|Présentation|Parcours|"
    r"شروط|التكوين|القبول|المعاليم|الشعب|البرنامج)\b.{0,95}$",
    re.IGNORECASE,
)
_MD_TABLE_SEP_RE = re.compile(r"^\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?$")
_BULLET_OR_RULE_RE = re.compile(r"^(?:[-*•▪▸►]|\d+[.)]|[a-zA-Z][.)])\s+")
_PREREQUISITE_LINE_RE = re.compile(
    r"\b(?:prérequis|prerequis|condition(?:s)?\s+d['’]admission|bac(?:calauréat)?|"
    r"moyenne|seuil|score|équivalence|admission\s+parallèle|شروط\s+القبول|باكالوريا|معدل)\b",
    re.IGNORECASE,
)
_PREREQUISITE_HEADING_RE = re.compile(
    r"\b(?:prérequis|prerequis|conditions?\s+d['’]admission|critères?\s+d['’]admission|"
    r"admission|éligibilité|شروط\s+القبول)\b",
    re.IGNORECASE,
)

# Sentence boundary regex: splits after ., !, ?, ؟, ؛ followed by whitespace,
# while avoiding common French/academic abbreviations (Art., M., Dr., p., etc.)
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bArt)(?<!\bFig)(?<!\bDr)(?<!\bPr)(?<!\bM)(?<!\bMme)(?<!\bMlle)(?<!\bNo)(?<!\bp)"
    r"(?<!\d)(?<=[.!?؟؛])\s+(?=[A-ZÀ-Ÿ0-9\u0600-\u06FF\"«(\[-])"
)

# Multilingual word/punctuation tokenizer for BPE-calibrated estimation
_LATIN_WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]+(?:['’_-][A-Za-zÀ-ÖØ-öø-ÿ0-9]+)*")
_ARABIC_WORD_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]+")
_PUNCT_RE = re.compile(r"[^\sA-Za-zÀ-ÖØ-öø-ÿ0-9\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_PROGRAM_CODE_RE = re.compile(r"\b(" + "|".join(sorted(KNOWN_PROGRAM_CODES)) + r")\b")


# ---------------------------------------------------------------------------
# Public Configuration & Output Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ChunkingConfig:
    """Configurable parameters for semantic & recursive document chunking."""

    chunk_size: int = DEFAULT_CHUNK_SIZE
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP
    min_chunk_tokens: int = DEFAULT_MIN_CHUNK_TOKENS
    include_context_header: bool = True
    preserve_tables: bool = True
    preserve_prerequisite_rules: bool = True
    token_estimator: Callable[[str], int] | None = None

    def __post_init__(self) -> None:
        if self.chunk_size <= 0:
            raise ValueError("chunk_size must be > 0.")
        if self.chunk_overlap < 0:
            raise ValueError("chunk_overlap must be >= 0.")
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be strictly less than chunk_size.")
        if self.min_chunk_tokens < 0:
            raise ValueError("min_chunk_tokens must be >= 0.")


@dataclass
class DocumentChunk:
    """A self-contained semantic chunk ready for embedding and `knowledge.chunks` storage."""

    chunk_index: int
    content: str
    raw_content: str
    context_header: str
    token_count: int
    char_count: int
    section_title: str | None
    section_ref: str | None
    page_number: int
    page_numbers: list[int]
    school_code: str
    document_title: str
    document_code: str | None = None
    program_codes: list[str] = field(default_factory=list)
    has_table: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_knowledge_chunk_dict(self) -> dict[str, Any]:
        """Return a dict aligned with `knowledge.chunks` ORM columns (excluding embedding)."""
        return {
            "chunk_index": self.chunk_index,
            "content": self.content,
            "section_ref": self.section_ref,
            "token_count": self.token_count,
            "chunk_metadata": self.metadata,
        }


# ---------------------------------------------------------------------------
# Token Estimation & Contextual Prefix Helpers
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Estimate BPE/SentencePiece token count for French, Arabic/Derja, and English text.

    Calibrated for ``BAAI/bge-m3`` (XLM-RoBERTa):
    - French/Latin words average ~1.3 subword tokens (accents, elisions like ``l'IIT``).
    - Arabic/Derja words average ~1.55 subword tokens (morphological affixes).
    - Standalone punctuation contributes ~0.5 tokens on average.
    """
    if not text or not text.strip():
        return 0

    latin_words = _LATIN_WORD_RE.findall(text)
    arabic_words = _ARABIC_WORD_RE.findall(text)
    puncts = _PUNCT_RE.findall(text)

    # Extra weight for long compound words (> 10 chars)
    latin_score = sum(1.3 if len(w) <= 10 else 1.3 + (len(w) - 10) * 0.2 for w in latin_words)
    arabic_score = sum(1.55 if len(w) <= 8 else 1.55 + (len(w) - 8) * 0.25 for w in arabic_words)
    punct_score = len(puncts) * 0.5

    return max(1, math.ceil(latin_score + arabic_score + punct_score))


def _normalize_school_code(school_code: str) -> str:
    cleaned = (school_code or "nau_common").strip().lower()
    return cleaned or "nau_common"


def _format_school_label(school_code: str) -> str:
    normalized = _normalize_school_code(school_code)
    return _SCHOOL_DISPLAY_LABELS.get(normalized, normalized.upper())


def build_context_header(
    school_code: str,
    document_title: str,
    section_title: str | None = None,
) -> str:
    """Build the standardized contextual prefix prepended to every chunk.

    Example:
        ``[École: IIT | Document: Brochure 2026 | Section: Cycle Ingénieur GLID]``
    """
    parts = [f"École: {_format_school_label(school_code)}"]
    clean_doc = (document_title or "").strip()
    if clean_doc:
        parts.append(f"Document: {clean_doc}")
    clean_section = (section_title or "").strip()
    if clean_section:
        parts.append(f"Section: {clean_section}")
    return "[" + " | ".join(parts) + "]"


def build_section_ref(section_title: str | None, page_number: int) -> str:
    """Build a compact <= 100-char citation reference for `knowledge.chunks.section_ref`."""
    page_prefix = f"p.{page_number}"
    if not section_title or not section_title.strip():
        return page_prefix
    candidate = f"{page_prefix} — {section_title.strip()}"
    if len(candidate) <= MAX_SECTION_REF_LENGTH:
        return candidate
    return candidate[: MAX_SECTION_REF_LENGTH - 1].rstrip() + "…"


def extract_program_codes(text: str) -> list[str]:
    """Detect known IIT/ISB/ISA program codes (e.g., GLID, SDIA, ARSI) in order of appearance."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _PROGRAM_CODE_RE.finditer(text):
        code = match.group(1)
        if code not in seen:
            seen.add(code)
            found.append(code)
    return found


# ---------------------------------------------------------------------------
# Internal Structural Parser
# ---------------------------------------------------------------------------


@dataclass
class _Block:
    """An atomic structural element parsed from an extracted document page."""

    kind: str  # "heading" | "table" | "rule" | "paragraph"
    text: str
    page_number: int
    section_title: str | None = None
    heading_level: int = 0
    table_header: str | None = None


def _is_all_caps_heading(line: str) -> bool:
    if len(line) < 4 or len(line) > 85:
        return False
    letters = [ch for ch in line if ch.isalpha()]
    if len(letters) < 3:
        return False
    return all(ch.isupper() for ch in letters)


def _is_pipe_table_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or "|" not in stripped:
        return False
    if _MD_TABLE_SEP_RE.match(stripped):
        return True
    # Standard markdown table row (`| a | b |`) or DOCX extracted row (`a | b | c`)
    pipe_count = stripped.count("|")
    if stripped.startswith("|") and stripped.endswith("|") and pipe_count >= 2:
        return True
    return pipe_count >= 2


def _detect_heading_line(
    line: str,
    next_line: str | None = None,
) -> tuple[str, int, bool] | None:
    """Detect if `line` is a heading.

    Returns ``(clean_heading_title, level, consumed_next_line)`` or ``None``.
    """
    stripped = line.strip()
    if not stripped or _is_pipe_table_line(stripped):
        return None

    md_match = _MD_ATX_HEADING_RE.match(stripped)
    if md_match:
        level = len(md_match.group(1))
        title = re.sub(r"^\*{1,3}(.+?)\*{1,3}$", r"\1", md_match.group(2)).strip()
        if title:
            return title, level, False

    if next_line is not None and _SETEXT_UNDERLINE_RE.match(next_line.strip()):
        if len(stripped) <= 100 and not stripped.startswith(("-", "*", "•")):
            level = 1 if next_line.strip().startswith("=") else 2
            return stripped, level, True

    if _NUMBERED_HEADING_RE.match(stripped):
        return stripped, 2, False

    if _SECTION_KEYWORD_RE.match(stripped) and len(stripped) <= 95 and not stripped.endswith("."):
        return stripped, 2, False

    if _is_all_caps_heading(stripped):
        return stripped, 1, False

    return None


def _parse_pages_into_blocks(
    pages: list[ExtractedPage],
    *,
    preserve_tables: bool,
    preserve_prerequisite_rules: bool,
) -> list[_Block]:
    """Parse page-indexed text into heading, table, prerequisite-rule, and paragraph blocks."""
    blocks: list[_Block] = []
    current_section: str | None = None
    in_prereq_section = False

    def _append_paragraph(
        buf: list[str],
        page_num: int,
        sec_title: str | None,
        prereq_flag: bool,
    ) -> None:
        if not buf:
            return
        joined = "\n".join(buf).strip()
        buf.clear()
        if not joined:
            return
        is_rule = preserve_prerequisite_rules and (
            prereq_flag or bool(_PREREQUISITE_LINE_RE.search(joined))
        )
        blocks.append(
            _Block(
                kind="rule" if is_rule else "paragraph",
                text=joined,
                page_number=page_num,
                section_title=sec_title,
            )
        )

    for page in pages:
        raw_text = (page.text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not raw_text:
            continue

        lines = raw_text.split("\n")
        i = 0
        n = len(lines)
        para_buffer: list[str] = []

        while i < n:
            line = lines[i]
            stripped = line.strip()

            # Blank line -> paragraph boundary
            if not stripped:
                _append_paragraph(para_buffer, page.page_number, current_section, in_prereq_section)
                i += 1
                continue

            # 1. Check for table block (consecutive pipe rows)
            if preserve_tables and _is_pipe_table_line(stripped):
                _append_paragraph(para_buffer, page.page_number, current_section, in_prereq_section)
                table_lines: list[str] = []
                while i < n and _is_pipe_table_line(lines[i].strip()):
                    table_lines.append(lines[i].strip())
                    i += 1

                # Determine table header (first row + optional markdown separator row)
                table_header: str | None = None
                if len(table_lines) >= 2 and _MD_TABLE_SEP_RE.match(table_lines[1]):
                    table_header = f"{table_lines[0]}\n{table_lines[1]}"
                elif table_lines:
                    table_header = table_lines[0]

                blocks.append(
                    _Block(
                        kind="table",
                        text="\n".join(table_lines),
                        page_number=page.page_number,
                        section_title=current_section,
                        table_header=table_header,
                    )
                )
                continue

            # 2. Check for heading
            next_line = lines[i + 1] if i + 1 < n else None
            heading_info = _detect_heading_line(stripped, next_line)
            if heading_info is not None:
                title, level, consumed_next = heading_info
                _append_paragraph(para_buffer, page.page_number, current_section, in_prereq_section)
                current_section = title
                in_prereq_section = bool(_PREREQUISITE_HEADING_RE.search(title))
                heading_text = stripped
                blocks.append(
                    _Block(
                        kind="heading",
                        text=heading_text,
                        page_number=page.page_number,
                        section_title=current_section,
                        heading_level=level,
                    )
                )
                i += 2 if consumed_next else 1
                continue

            # 3. Check for atomic bullet / prerequisite rule line
            if preserve_prerequisite_rules and _BULLET_OR_RULE_RE.match(stripped):
                _append_paragraph(para_buffer, page.page_number, current_section, in_prereq_section)
                # Gather continuation indented lines belonging to the same bullet item
                rule_lines = [stripped]
                i += 1
                while i < n:
                    nxt = lines[i]
                    nxt_stripped = nxt.strip()
                    if (
                        not nxt_stripped
                        or _BULLET_OR_RULE_RE.match(nxt_stripped)
                        or _is_pipe_table_line(nxt_stripped)
                        or _detect_heading_line(nxt_stripped, lines[i + 1] if i + 1 < n else None)
                        is not None
                    ):
                        break
                    # Only attach continuation line if it looks indented or short continuation
                    if nxt.startswith(("  ", "\t")):
                        rule_lines.append(nxt_stripped)
                        i += 1
                    else:
                        break

                blocks.append(
                    _Block(
                        kind="rule",
                        text=" ".join(rule_lines),
                        page_number=page.page_number,
                        section_title=current_section,
                    )
                )
                continue

            # 4. Regular paragraph line
            para_buffer.append(stripped)
            i += 1

        _append_paragraph(para_buffer, page.page_number, current_section, in_prereq_section)

    return blocks


# ---------------------------------------------------------------------------
# Recursive Oversized Block Splitting
# ---------------------------------------------------------------------------


def _split_table_block(
    block: _Block,
    max_tokens: int,
    count_tokens: Callable[[str], int],
) -> list[_Block]:
    """Split an oversized table ONLY between complete rows, repeating the table header."""
    if count_tokens(block.text) <= max_tokens:
        return [block]

    rows = [r for r in block.text.split("\n") if r.strip()]
    if len(rows) <= 1:
        return [block]

    has_md_sep = len(rows) >= 2 and _MD_TABLE_SEP_RE.match(rows[1]) is not None
    header_rows = rows[:2] if has_md_sep else rows[:1]
    data_rows = rows[2:] if has_md_sep else rows[1:]
    if not data_rows:
        return [block]

    header_text = "\n".join(header_rows)
    parts: list[_Block] = []
    current_rows = list(header_rows)

    for row in data_rows:
        candidate = "\n".join([*current_rows, row])
        if len(current_rows) > len(header_rows) and count_tokens(candidate) > max_tokens:
            parts.append(
                _Block(
                    kind="table",
                    text="\n".join(current_rows),
                    page_number=block.page_number,
                    section_title=block.section_title,
                    table_header=header_text,
                )
            )
            current_rows = [*header_rows, row]
        else:
            current_rows.append(row)

    if len(current_rows) > len(header_rows) or not parts:
        parts.append(
            _Block(
                kind="table",
                text="\n".join(current_rows),
                page_number=block.page_number,
                section_title=block.section_title,
                table_header=header_text,
            )
        )

    return parts


def _split_text_recursively(
    text: str,
    max_tokens: int,
    count_tokens: Callable[[str], int],
) -> list[str]:
    """Recursively split an oversized prose block by sentences -> lines -> clauses -> words."""
    clean = text.strip()
    if not clean or count_tokens(clean) <= max_tokens:
        return [clean] if clean else []

    # Level 1: Split by sentences
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()]
    if len(sentences) > 1:
        return _pack_units(sentences, " ", max_tokens, count_tokens)

    # Level 2: Split by newlines
    lines = [ln.strip() for ln in clean.split("\n") if ln.strip()]
    if len(lines) > 1:
        return _pack_units(lines, "\n", max_tokens, count_tokens)

    # Level 3: Split by clause punctuation (semicolons / Arabic semicolons / colons)
    clauses = [c.strip() for c in re.split(r"(?<=[;؛:])\s+", clean) if c.strip()]
    if len(clauses) > 1:
        return _pack_units(clauses, " ", max_tokens, count_tokens)

    # Level 4: Split by words (never mid-word)
    words = clean.split()
    if len(words) <= 1:
        return [clean]

    pieces: list[str] = []
    buf: list[str] = []
    for word in words:
        candidate = " ".join([*buf, word])
        if buf and count_tokens(candidate) > max_tokens:
            pieces.append(" ".join(buf))
            buf = [word]
        else:
            buf.append(word)
    if buf:
        pieces.append(" ".join(buf))
    return pieces


def _pack_units(
    units: list[str],
    separator: str,
    max_tokens: int,
    count_tokens: Callable[[str], int],
) -> list[str]:
    """Greedily pack text units into bounded pieces, recursively splitting oversized units."""
    pieces: list[str] = []
    current: list[str] = []

    for unit in units:
        if count_tokens(unit) > max_tokens:
            if current:
                pieces.append(separator.join(current))
                current = []
            pieces.extend(_split_text_recursively(unit, max_tokens, count_tokens))
            continue

        candidate = separator.join([*current, unit]) if current else unit
        if current and count_tokens(candidate) > max_tokens:
            pieces.append(separator.join(current))
            current = [unit]
        else:
            current.append(unit)

    if current:
        pieces.append(separator.join(current))
    return pieces


def _extract_overlap_tail(
    blocks: list[_Block],
    overlap_tokens: int,
    count_tokens: Callable[[str], int],
) -> list[_Block]:
    """Select trailing non-heading/non-table blocks fitting within `overlap_tokens`."""
    if overlap_tokens <= 0 or not blocks:
        return []

    tail: list[_Block] = []
    used = 0

    for blk in reversed(blocks):
        if blk.kind in ("heading", "table"):
            continue
        blk_tokens = count_tokens(blk.text)
        if blk_tokens <= overlap_tokens - used:
            tail.insert(0, blk)
            used += blk_tokens
        elif not tail:
            # Extract trailing complete sentences from a large paragraph/rule
            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(blk.text) if s.strip()]
            chosen_sents: list[str] = []
            sent_tokens = 0
            for sent in reversed(sentences):
                st = count_tokens(sent)
                if st <= overlap_tokens - sent_tokens:
                    chosen_sents.insert(0, sent)
                    sent_tokens += st
                else:
                    break
            if chosen_sents:
                tail.insert(
                    0,
                    _Block(
                        kind=blk.kind,
                        text=" ".join(chosen_sents),
                        page_number=blk.page_number,
                        section_title=blk.section_title,
                    ),
                )
            else:
                # Fallback: take trailing words up to overlap_tokens
                words = blk.text.split()
                chosen_words: list[str] = []
                for w in reversed(words):
                    candidate = " ".join([w, *chosen_words])
                    if count_tokens(candidate) <= overlap_tokens:
                        chosen_words.insert(0, w)
                    else:
                        break
                if chosen_words:
                    tail.insert(
                        0,
                        _Block(
                            kind=blk.kind,
                            text=" ".join(chosen_words),
                            page_number=blk.page_number,
                            section_title=blk.section_title,
                        ),
                    )
            break
        else:
            break

    return tail


# ---------------------------------------------------------------------------
# Core Chunk Assembly
# ---------------------------------------------------------------------------


def chunk_pages(
    pages: list[ExtractedPage],
    *,
    school_code: str,
    document_title: str,
    document_code: str | None = None,
    config: ChunkingConfig | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> list[DocumentChunk]:
    """Split a sequence of `ExtractedPage` objects into semantic, context-prefixed chunks.

    Args:
        pages: Page-indexed text extracted by ``document_extractor_service``.
        school_code: Target school identifier (``iit``, ``isb``, ``isa``, ``nau_common``).
        document_title: Official document title (used in contextual header & citations).
        document_code: Optional stable document code (e.g. ``IIT-BROCHURE-2026``).
        config: Optional ``ChunkingConfig`` overriding chunk size/overlap/flags.
        extra_metadata: Optional metadata merged into every chunk's ``metadata`` dict.

    Returns:
        Ordered list of ``DocumentChunk`` instances with rich metadata and token counts.
    """
    cfg = config or ChunkingConfig()
    count_tokens = cfg.token_estimator or estimate_tokens
    norm_school = _normalize_school_code(school_code)
    clean_doc_title = (document_title or "").strip()

    if not pages:
        return []

    raw_blocks = _parse_pages_into_blocks(
        pages,
        preserve_tables=cfg.preserve_tables,
        preserve_prerequisite_rules=cfg.preserve_prerequisite_rules,
    )
    if not raw_blocks:
        return []

    def _body_budget_for(section_title: str | None) -> int:
        if not cfg.include_context_header:
            return cfg.chunk_size
        header = build_context_header(norm_school, clean_doc_title, section_title)
        header_tokens = count_tokens(header)
        # Keep at least 32 tokens for body even if chunk_size is configured very small
        return max(32, cfg.chunk_size - header_tokens)

    # Expand any single oversized block into bounded sub-blocks before packing
    normalized_blocks: list[_Block] = []
    for blk in raw_blocks:
        budget = _body_budget_for(blk.section_title)
        if blk.kind == "table" and cfg.preserve_tables:
            normalized_blocks.extend(_split_table_block(blk, budget, count_tokens))
        elif blk.kind in ("paragraph", "rule") and count_tokens(blk.text) > budget:
            # Prerequisite rules stay intact unless a single rule itself exceeds the full budget
            for piece in _split_text_recursively(blk.text, budget, count_tokens):
                normalized_blocks.append(
                    _Block(
                        kind=blk.kind,
                        text=piece,
                        page_number=blk.page_number,
                        section_title=blk.section_title,
                    )
                )
        else:
            normalized_blocks.append(blk)

    # Pack blocks into section-aware chunks with intra-section overlap
    assembled_chunks: list[tuple[str | None, list[_Block]]] = []
    current_blocks: list[_Block] = []
    current_section: str | None = None

    def _has_body(blks: list[_Block]) -> bool:
        return any(b.kind != "heading" for b in blks)

    def _blocks_text(blks: list[_Block]) -> str:
        return "\n\n".join(b.text for b in blks if b.text.strip())

    def _flush_current() -> None:
        nonlocal current_blocks
        if current_blocks:
            assembled_chunks.append((current_section, current_blocks))
            current_blocks = []

    for blk in normalized_blocks:
        # Heading transition: flush if current chunk has body content OR adding
        # this heading would exceed budget (e.g. many consecutive headings without body).
        if blk.kind == "heading":
            heading_budget = _body_budget_for(current_section or blk.section_title)
            if _has_body(current_blocks) or (
                current_blocks
                and count_tokens(_blocks_text([*current_blocks, blk])) > heading_budget
            ):
                _flush_current()
            current_section = blk.section_title
            current_blocks.append(blk)
            continue

        if current_section is None and blk.section_title is not None:
            current_section = blk.section_title

        budget = _body_budget_for(current_section)
        candidate_text = _blocks_text([*current_blocks, blk])
        candidate_tokens = count_tokens(candidate_text)

        if current_blocks and candidate_tokens > budget:
            if _has_body(current_blocks):
                # Flush current chunk and compute intra-section overlap
                finished_blocks = list(current_blocks)
                _flush_current()

                # Do not inject prose overlap right before a continuation table
                if blk.kind != "table" and cfg.chunk_overlap > 0:
                    max_overlap = min(
                        cfg.chunk_overlap, max(0, budget - count_tokens(blk.text) - 4)
                    )
                    overlap_blocks = _extract_overlap_tail(
                        finished_blocks, max_overlap, count_tokens
                    )
                    current_blocks = [*overlap_blocks, blk]
                else:
                    current_blocks = [blk]
            elif len(current_blocks) > 1:
                # Multiple consecutive headings accumulated before a body block:
                # flush earlier headings and keep the last heading with its body if it fits.
                last_heading = current_blocks[-1]
                earlier_headings = current_blocks[:-1]
                assembled_chunks.append((earlier_headings[-1].section_title, earlier_headings))
                if count_tokens(_blocks_text([last_heading, blk])) <= budget:
                    current_blocks = [last_heading, blk]
                else:
                    assembled_chunks.append((last_heading.section_title, [last_heading]))
                    current_blocks = [blk]
            else:
                current_blocks.append(blk)
        else:
            current_blocks.append(blk)

    _flush_current()

    # Build final DocumentChunk objects with contextual headers and rich metadata
    result: list[DocumentChunk] = []
    base_extra = dict(extra_metadata or {})

    for idx, (sec_title, blks) in enumerate(assembled_chunks):
        raw_body = _blocks_text(blks).strip()
        if not raw_body:
            continue

        header = (
            build_context_header(norm_school, clean_doc_title, sec_title)
            if cfg.include_context_header
            else ""
        )
        final_content = f"{header}\n{raw_body}" if header else raw_body
        tok_count = max(1, count_tokens(final_content))

        page_nums = sorted({b.page_number for b in blks})
        first_page = page_nums[0] if page_nums else 1
        sec_ref = build_section_ref(sec_title, first_page)
        has_table = any(b.kind == "table" for b in blks)
        program_codes = extract_program_codes(final_content)

        chunk_meta: dict[str, Any] = {
            **base_extra,
            "chunk_index": idx,
            "section_title": sec_title,
            "page_number": first_page,
            "page_numbers": page_nums,
            "token_count": tok_count,
            "school_code": norm_school,
            "document_title": clean_doc_title,
            "program_codes": program_codes,
            "has_table": has_table,
        }
        if document_code:
            chunk_meta["document_code"] = document_code

        result.append(
            DocumentChunk(
                chunk_index=idx,
                content=final_content,
                raw_content=raw_body,
                context_header=header,
                token_count=tok_count,
                char_count=len(final_content),
                section_title=sec_title,
                section_ref=sec_ref,
                page_number=first_page,
                page_numbers=page_nums,
                school_code=norm_school,
                document_title=clean_doc_title,
                document_code=document_code,
                program_codes=program_codes,
                has_table=has_table,
                metadata=chunk_meta,
            )
        )

    # Ensure strictly sequential 0-based chunk_index even if any empty group was skipped
    for seq_idx, chunk in enumerate(result):
        if chunk.chunk_index != seq_idx:
            chunk.chunk_index = seq_idx
            chunk.metadata["chunk_index"] = seq_idx

    return result


def chunk_extraction_result(
    extraction: ExtractionResult,
    *,
    school_code: str,
    document_title: str,
    document_code: str | None = None,
    config: ChunkingConfig | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> list[DocumentChunk]:
    """Convenience wrapper accepting an ``ExtractionResult`` from SA-52 directly."""
    merged_meta = dict(extra_metadata or {})
    if extraction.source_format and "source_format" not in merged_meta:
        merged_meta["source_format"] = extraction.source_format
    return chunk_pages(
        extraction.pages,
        school_code=school_code,
        document_title=document_title,
        document_code=document_code,
        config=config,
        extra_metadata=merged_meta,
    )


def chunk_text(
    text: str,
    *,
    school_code: str,
    document_title: str,
    document_code: str | None = None,
    page_number: int = 1,
    config: ChunkingConfig | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> list[DocumentChunk]:
    """Convenience wrapper to chunk a single plain-text or Markdown string."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    page = ExtractedPage(
        page_number=page_number,
        text=cleaned,
        char_count=len(cleaned),
    )
    return chunk_pages(
        [page],
        school_code=school_code,
        document_title=document_title,
        document_code=document_code,
        config=config,
        extra_metadata=extra_metadata,
    )
