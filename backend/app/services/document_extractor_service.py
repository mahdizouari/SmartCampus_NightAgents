"""Multi-format Document Text Extraction Service (SA-52 / GitHub Issue #93).

Extracts clean, page-indexed Unicode text (French, Arabic, English) from:
- PDF brochures & regulations (``application/pdf``, ``.pdf``) via ``pypdf``
- DOCX Word documents (``application/vnd.openxmlformats-officedocument.wordprocessingml.document``,
  ``.docx``) via stdlib ``zipfile`` + XML parsing (preserving headings & tables)
- Markdown & plain-text regulations (``text/markdown``, ``text/plain``, ``.md``, ``.txt``)
- HTML pages (``text/html``, ``.html``, ``.htm``) via ``beautifulsoup4``
- JSON FAQ corpora (``application/json``, ``.json``)

Features:
- Preserves page boundaries (``page_number``, 1-indexed) and section headings.
- Preserves French accented characters and Arabic Unicode script.
- Strips control characters, normalizes whitespace, and removes noisy repeating headers/footers.
- Explicitly flags unreadable (e.g. scanned image-only PDFs) or incomplete extractions.
"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import EmptyFileError, PdfReadError

logger = logging.getLogger(__name__)

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_DOCX_XML_SIZE_BYTES = 20 * 1024 * 1024  # 20 MB safe uncompressed XML cap

# Control chars to strip (keeps \n and \t)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")
_MULTI_SPACE_RE = re.compile(r"[ \t\u00a0]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

# Noisy page-number / footer patterns
_PAGE_NUMBER_LINE_RE = re.compile(
    r"^(?:page\s+\d+(?:\s*(?:/|sur|of)\s*\d+)?|-?\s*\d+\s*-?|\d+\s*/\s*\d+)$",
    re.IGNORECASE,
)

# Heading detection patterns
_MD_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_NUMBERED_HEADING_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?|[IVXLCDM]+\.)\s+[A-ZÀ-Ÿ\u0600-\u06FF].{2,90}$"
)
_SECTION_KEYWORD_RE = re.compile(
    r"^(?:Chapitre|Section|Article|Titre|Filière|Programme|Conditions|Frais|Admission|"
    r"Prérequis|Objectifs|Débouchés|Présentation)\b.{0,90}$",
    re.IGNORECASE,
)
_YAML_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n.*?\r?\n---\s*(?:\r?\n|$)", re.DOTALL)

_EXT_TO_MIME: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": DOCX_MIME,
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".html": "text/html",
    ".htm": "text/html",
    ".json": "application/json",
}

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class DocumentExtractionError(ValueError):
    """Raised when a document cannot be read, parsed, or yields no extractable text."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "EXTRACTION_FAILED",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.details = details or {}


@dataclass
class ExtractedPage:
    """Structured text extracted from a single logical or physical page."""

    page_number: int
    text: str
    char_count: int
    detected_headings: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_format: str = ""


@dataclass
class ExtractionResult:
    """Aggregated extraction output with completeness and readability diagnostics."""

    pages: list[ExtractedPage]
    total_pages: int
    total_chars: int
    detected_headings: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    is_incomplete: bool = False
    source_format: str = ""


# ---------------------------------------------------------------------------
# Text Normalization & Structural Helpers
# ---------------------------------------------------------------------------


def _clean_text(raw: str) -> str:
    """Normalize line endings, strip control characters, and collapse noisy whitespace."""
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS_RE.sub("", text)
    cleaned_lines: list[str] = []
    for line in text.split("\n"):
        normalized = _MULTI_SPACE_RE.sub(" ", line).strip()
        cleaned_lines.append(normalized)
    joined = "\n".join(cleaned_lines)
    joined = _MULTI_NEWLINE_RE.sub("\n\n", joined)
    return joined.strip()


def _is_all_caps_heading(line: str) -> bool:
    """Return True if a short standalone line is an ALL-CAPS heading."""
    if len(line) < 4 or len(line) > 85:
        return False
    letters = [ch for ch in line if ch.isalpha()]
    if len(letters) < 3:
        return False
    return all(ch.isupper() for ch in letters)


def _detect_headings(text: str, *, is_markdown: bool = False) -> list[str]:
    """Extract section titles/headings from normalized text without duplicates."""
    headings: list[str] = []
    seen: set[str] = set()
    lines = text.split("\n")

    def _add(title: str) -> None:
        clean_title = title.strip()
        if is_markdown:
            clean_title = re.sub(r"^\*{1,3}(.+?)\*{1,3}$", r"\1", clean_title).strip()
        if clean_title and clean_title not in seen:
            seen.add(clean_title)
            headings.append(clean_title)

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue

        if is_markdown:
            md_match = _MD_ATX_HEADING_RE.match(stripped)
            if md_match:
                _add(md_match.group(2))
                continue
            # Setext headings (Title\n=== or Title\n---)
            if idx + 1 < len(lines):
                next_line = lines[idx + 1].strip()
                is_underline = (
                    bool(next_line)
                    and (set(next_line) <= {"="} or set(next_line) <= {"-"})
                    and len(next_line) >= 3
                )
                if is_underline:
                    if len(stripped) <= 100 and not stripped.startswith(("-", "*")):
                        _add(stripped)
                        continue

        if _NUMBERED_HEADING_RE.match(stripped):
            _add(stripped)
        elif _SECTION_KEYWORD_RE.match(stripped) and len(stripped) <= 90:
            _add(stripped)
        elif _is_all_caps_heading(stripped):
            _add(stripped)

    return headings


def _strip_noisy_headers_footers(raw_pages: list[str]) -> list[str]:
    """Remove standalone page numbers and repeating headers/footers across multi-page PDFs."""
    if not raw_pages:
        return raw_pages

    num_pages = len(raw_pages)
    first_lines: Counter[str] = Counter()
    last_lines: Counter[str] = Counter()

    split_pages: list[list[str]] = []
    for page_text in raw_pages:
        lines = [ln.strip() for ln in page_text.split("\n") if ln.strip()]
        split_pages.append(lines)
        if lines:
            if len(lines[0]) <= 100:
                first_lines[lines[0]] += 1
            if len(lines) > 1 and len(lines[-1]) <= 100:
                last_lines[lines[-1]] += 1

    # Identify lines that repeat on at least half of pages (when >= 3 pages)
    min_repeat = max(2, num_pages // 2)
    repeated_headers = {
        line for line, count in first_lines.items() if num_pages >= 3 and count >= min_repeat
    }
    repeated_footers = {
        line for line, count in last_lines.items() if num_pages >= 3 and count >= min_repeat
    }

    cleaned_pages: list[str] = []
    for lines in split_pages:
        filtered: list[str] = []
        for idx, line in enumerate(lines):
            if _PAGE_NUMBER_LINE_RE.match(line):
                continue
            if idx == 0 and line in repeated_headers:
                continue
            if idx == len(lines) - 1 and line in repeated_footers:
                continue
            filtered.append(line)
        cleaned_pages.append(_clean_text("\n".join(filtered)))

    return cleaned_pages


def _resolve_content_type(content_type: str | None, filename: str) -> str:
    """Resolve canonical MIME type from explicit content_type or filename extension."""
    if content_type:
        base_mime = content_type.split(";")[0].strip().lower()
        if base_mime and base_mime != "application/octet-stream":
            return base_mime

    ext = Path(filename).suffix.lower() if filename else ""
    if ext in _EXT_TO_MIME:
        return _EXT_TO_MIME[ext]

    raise DocumentExtractionError(
        f"Unsupported or unrecognized format (content_type='{content_type}', "
        f"filename='{filename}').",
        reason="UNSUPPORTED_FORMAT",
        details={"content_type": content_type, "filename": filename},
    )


def _decode_text_bytes(raw_bytes: bytes) -> str:
    """Decode text bytes cleanly (UTF-8 with BOM, fallback to Windows-1252/Latin-1)."""
    if b"\x00" in raw_bytes[:1024]:
        raise DocumentExtractionError(
            "Binary null bytes detected in text document.",
            reason="CORRUPTED_TEXT",
        )
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DocumentExtractionError(
        "Unable to decode document text with supported encodings.",
        reason="ENCODING_ERROR",
    )


# ---------------------------------------------------------------------------
# Format-Specific Extractors
# ---------------------------------------------------------------------------


def _extract_pdf_pages(raw_bytes: bytes) -> list[ExtractedPage]:
    """Extract page-indexed text from a PDF using pypdf."""
    if not raw_bytes.lstrip().startswith(b"%PDF-"):
        raise DocumentExtractionError(
            "Invalid or corrupted PDF: missing %PDF- signature.",
            reason="CORRUPTED_PDF",
        )

    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        if reader.is_encrypted:
            try:
                decrypt_status = reader.decrypt("")
                if decrypt_status == 0:
                    raise DocumentExtractionError(
                        "PDF is password-protected and cannot be read.",
                        reason="ENCRYPTED_PDF",
                    )
            except DocumentExtractionError:
                raise
            except Exception as exc:
                raise DocumentExtractionError(
                    f"Failed to decrypt PDF: {exc}",
                    reason="ENCRYPTED_PDF",
                ) from exc

        num_pages = len(reader.pages)
        if num_pages == 0:
            raise DocumentExtractionError(
                "PDF contains 0 pages.",
                reason="EMPTY_PDF",
            )

        raw_page_texts: list[str] = []
        extraction_errors: list[int] = []
        for idx, page in enumerate(reader.pages, start=1):
            try:
                page_txt = page.extract_text() or ""
            except Exception as exc:
                logger.warning("Failed to extract text from PDF page %d: %s", idx, exc)
                page_txt = ""
                extraction_errors.append(idx)
            raw_page_texts.append(page_txt)

    except DocumentExtractionError:
        raise
    except (PdfReadError, EmptyFileError, Exception) as exc:
        raise DocumentExtractionError(
            f"Corrupted or unreadable PDF file: {exc}",
            reason="CORRUPTED_PDF",
        ) from exc

    normalized_pages = _strip_noisy_headers_footers(raw_page_texts)
    non_empty_count = sum(1 for txt in normalized_pages if txt)

    if non_empty_count == 0:
        raise DocumentExtractionError(
            f"PDF is unreadable or image-only (0 extractable chars across {num_pages} page(s)).",
            reason="UNREADABLE_SCANNED_PDF",
            details={"total_pages": num_pages},
        )

    pages: list[ExtractedPage] = []
    for idx, text in enumerate(normalized_pages, start=1):
        warnings: list[str] = []
        if idx in extraction_errors:
            warnings.append(f"page_{idx}_extraction_error")
        elif not text:
            warnings.append(f"page_{idx}_empty_or_scanned")
            logger.warning("PDF page %d yielded no extractable text (possible scanned page).", idx)

        headings = _detect_headings(text, is_markdown=False)
        pages.append(
            ExtractedPage(
                page_number=idx,
                text=text,
                char_count=len(text),
                detected_headings=headings,
                warnings=warnings,
                source_format="application/pdf",
            )
        )

    return pages


def _extract_docx_pages(raw_bytes: bytes) -> list[ExtractedPage]:
    """Extract structured text and headings from a DOCX archive using stdlib zipfile + XML."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                raise DocumentExtractionError(
                    "Invalid DOCX archive: missing word/document.xml.",
                    reason="CORRUPTED_DOCX",
                )
            info = zf.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_SIZE_BYTES:
                raise DocumentExtractionError(
                    f"DOCX document.xml exceeds maximum safe uncompressed size of "
                    f"{MAX_DOCX_XML_SIZE_BYTES // (1024 * 1024)}MB ({info.file_size} bytes).",
                    reason="DOCX_TOO_LARGE",
                    details={
                        "uncompressed_bytes": info.file_size,
                        "max_allowed_bytes": MAX_DOCX_XML_SIZE_BYTES,
                    },
                )
            xml_bytes = zf.read("word/document.xml")
    except DocumentExtractionError:
        raise
    except (zipfile.BadZipFile, Exception) as exc:
        raise DocumentExtractionError(
            f"Corrupted or unreadable DOCX file: {exc}",
            reason="CORRUPTED_DOCX",
        ) from exc

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise DocumentExtractionError(
            f"Corrupted XML inside DOCX document: {exc}",
            reason="CORRUPTED_DOCX",
        ) from exc

    body = root.find(f"{_W_NS}body")
    if body is None:
        raise DocumentExtractionError(
            "DOCX document has no body element.",
            reason="CORRUPTED_DOCX",
        )

    paragraphs: list[str] = []
    xml_headings: list[str] = []

    def _extract_paragraph_text(p_elem: ET.Element) -> str:
        texts = [t.text for t in p_elem.iter(f"{_W_NS}t") if t.text]
        return "".join(texts).strip()

    for child in body:
        tag = child.tag
        if tag == f"{_W_NS}p":
            p_text = _extract_paragraph_text(child)
            if not p_text:
                continue
            p_style = child.find(f"{_W_NS}pPr/{_W_NS}pStyle")
            style_val = p_style.attrib.get(f"{_W_NS}val", "") if p_style is not None else ""
            if any(k in style_val.lower() for k in ("heading", "titre", "title")):
                xml_headings.append(p_text)
            paragraphs.append(p_text)
        elif tag == f"{_W_NS}tbl":
            for row in child.findall(f".//{_W_NS}tr"):
                cells = []
                for cell in row.findall(f"{_W_NS}tc"):
                    cell_parts = [
                        _extract_paragraph_text(p)
                        for p in cell.findall(f".//{_W_NS}p")
                    ]
                    cell_txt = " ".join(c for c in cell_parts if c)
                    if cell_txt:
                        cells.append(cell_txt)
                if cells:
                    paragraphs.append(" | ".join(cells))

    cleaned = _clean_text("\n\n".join(paragraphs))
    if not cleaned:
        raise DocumentExtractionError(
            "DOCX document contains no extractable text.",
            reason="UNREADABLE_EMPTY_DOCX",
        )

    heuristic_headings = _detect_headings(cleaned, is_markdown=False)
    combined_headings: list[str] = []
    seen: set[str] = set()
    for h in [*xml_headings, *heuristic_headings]:
        if h not in seen:
            seen.add(h)
            combined_headings.append(h)

    return [
        ExtractedPage(
            page_number=1,
            text=cleaned,
            char_count=len(cleaned),
            detected_headings=combined_headings,
            warnings=[],
            source_format=DOCX_MIME,
        )
    ]


def _extract_text_or_markdown_pages(
    raw_bytes: bytes,
    *,
    is_markdown: bool,
    source_format: str,
) -> list[ExtractedPage]:
    """Extract normalized text and headings from Markdown or plain-text files."""
    decoded = _decode_text_bytes(raw_bytes)
    if is_markdown:
        decoded = _YAML_FRONTMATTER_RE.sub("", decoded, count=1)
    # Split on explicit form-feed page breaks if present
    raw_sections = decoded.split("\f") if "\f" in decoded else [decoded]

    pages: list[ExtractedPage] = []
    for idx, section in enumerate(raw_sections, start=1):
        cleaned = _clean_text(section)
        if not cleaned and len(raw_sections) > 1:
            pages.append(
                ExtractedPage(
                    page_number=idx,
                    text="",
                    char_count=0,
                    detected_headings=[],
                    warnings=[f"page_{idx}_empty"],
                    source_format=source_format,
                )
            )
            continue
        if cleaned:
            headings = _detect_headings(cleaned, is_markdown=is_markdown)
            pages.append(
                ExtractedPage(
                    page_number=idx,
                    text=cleaned,
                    char_count=len(cleaned),
                    detected_headings=headings,
                    warnings=[],
                    source_format=source_format,
                )
            )

    if not pages or all(p.char_count == 0 for p in pages):
        raise DocumentExtractionError(
            "Text/Markdown document contains no extractable content.",
            reason="EMPTY_DOCUMENT",
        )

    return pages


def _extract_html_pages(raw_bytes: bytes) -> list[ExtractedPage]:
    """Extract clean readable text and headings from HTML documents."""
    decoded = _decode_text_bytes(raw_bytes)
    soup = BeautifulSoup(decoded, "html.parser")

    for noisy_tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        noisy_tag.decompose()

    headings: list[str] = []
    seen: set[str] = set()
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        h_text = _clean_text(tag.get_text(" ", strip=True))
        if h_text and h_text not in seen:
            seen.add(h_text)
            headings.append(h_text)

    raw_text = soup.get_text(separator="\n")
    cleaned = _clean_text(raw_text)
    if not cleaned:
        raise DocumentExtractionError(
            "HTML document contains no extractable text.",
            reason="EMPTY_DOCUMENT",
        )

    return [
        ExtractedPage(
            page_number=1,
            text=cleaned,
            char_count=len(cleaned),
            detected_headings=headings,
            warnings=[],
            source_format="text/html",
        )
    ]


def _extract_json_faq_pages(raw_bytes: bytes) -> list[ExtractedPage]:
    """Extract structured Q&A / sections from JSON FAQ corpora."""
    decoded = _decode_text_bytes(raw_bytes)
    try:
        data = json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise DocumentExtractionError(
            f"Invalid JSON FAQ document: {exc}",
            reason="INVALID_JSON",
        ) from exc

    entries: list[Any]
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        for key in ("faqs", "items", "questions", "entries", "data"):
            if isinstance(data.get(key), list):
                entries = data[key]
                break
        else:
            entries = [data]
    else:
        raise DocumentExtractionError(
            "JSON FAQ root must be an object or list of FAQ entries.",
            reason="INVALID_JSON",
        )

    blocks: list[str] = []
    headings: list[str] = []

    for item in entries:
        if isinstance(item, dict):
            title = (
                item.get("question")
                or item.get("q")
                or item.get("title")
                or item.get("heading")
            )
            body = (
                item.get("answer")
                or item.get("a")
                or item.get("content")
                or item.get("text")
                or item.get("response")
            )
            category = item.get("category") or item.get("section")
            parts: list[str] = []
            if category:
                parts.append(f"[{_clean_text(str(category))}]")
            if title:
                clean_title = _clean_text(str(title))
                if clean_title:
                    headings.append(clean_title)
                    parts.append(f"Q: {clean_title}")
            if body:
                clean_body = _clean_text(str(body))
                if clean_body:
                    parts.append(f"R: {clean_body}")
            if not parts:
                parts.append(_clean_text(json.dumps(item, ensure_ascii=False)))
            blocks.append("\n".join(parts))
        elif item is not None:
            clean_item = _clean_text(str(item))
            if clean_item:
                blocks.append(clean_item)

    cleaned = _clean_text("\n\n".join(blocks))
    if not cleaned:
        raise DocumentExtractionError(
            "JSON FAQ corpus contains no extractable text.",
            reason="EMPTY_DOCUMENT",
        )

    return [
        ExtractedPage(
            page_number=1,
            text=cleaned,
            char_count=len(cleaned),
            detected_headings=headings,
            warnings=[],
            source_format="application/json",
        )
    ]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_document_pages(
    raw_bytes: bytes,
    content_type: str | None = None,
    filename: str = "",
) -> list[ExtractedPage]:
    """Extract clean, page-indexed Unicode text and headings from an uploaded document.

    Supports PDF, DOCX, Markdown, plain text, HTML, and JSON FAQ corpora.
    Raises ``DocumentExtractionError`` on empty, corrupted, encrypted, or unreadable inputs.
    """
    if not raw_bytes or len(raw_bytes.strip()) == 0:
        raise DocumentExtractionError(
            "Cannot extract text from an empty (0-byte) document.",
            reason="EMPTY_FILE",
        )

    mime = _resolve_content_type(content_type, filename)

    if mime == "application/pdf":
        return _extract_pdf_pages(raw_bytes)
    if mime == DOCX_MIME:
        return _extract_docx_pages(raw_bytes)
    if mime == "text/markdown":
        return _extract_text_or_markdown_pages(
            raw_bytes, is_markdown=True, source_format="text/markdown"
        )
    if mime == "text/plain":
        return _extract_text_or_markdown_pages(
            raw_bytes, is_markdown=False, source_format="text/plain"
        )
    if mime == "text/html":
        return _extract_html_pages(raw_bytes)
    if mime == "application/json":
        return _extract_json_faq_pages(raw_bytes)

    raise DocumentExtractionError(
        f"Unsupported content type for text extraction: '{mime}'.",
        reason="UNSUPPORTED_FORMAT",
        details={"content_type": mime, "filename": filename},
    )


def extract_document(
    raw_bytes: bytes,
    content_type: str | None = None,
    filename: str = "",
) -> ExtractionResult:
    """Extract document pages along with aggregated completeness and warning metadata."""
    pages = extract_document_pages(raw_bytes, content_type=content_type, filename=filename)

    all_warnings: list[str] = []
    all_headings: list[str] = []
    seen_headings: set[str] = set()

    for page in pages:
        all_warnings.extend(page.warnings)
        for h in page.detected_headings:
            if h not in seen_headings:
                seen_headings.add(h)
                all_headings.append(h)

    return ExtractionResult(
        pages=pages,
        total_pages=len(pages),
        total_chars=sum(p.char_count for p in pages),
        detected_headings=all_headings,
        warnings=all_warnings,
        is_incomplete=len(all_warnings) > 0,
        source_format=pages[0].source_format if pages else "",
    )
