"""Unit tests for SA-52 multi-format document text extraction service."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.services.document_extractor_service import (
    DOCX_MIME,
    DocumentExtractionError,
    extract_document,
    extract_document_pages,
)

# ---------------------------------------------------------------------------
# Helpers to build real in-memory PDF and DOCX files
# ---------------------------------------------------------------------------


def _build_pdf_bytes(page_lines: list[list[str]]) -> bytes:
    """Create a valid multi-page PDF in memory with standard Helvetica text streams."""
    writer = PdfWriter()
    font_dict = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    font_ref = writer._add_object(font_dict)

    for lines in page_lines:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        if lines:
            ops = ["BT", "/F1 12 Tf", "72 740 Td", "16 TL"]
            for idx, line in enumerate(lines):
                escaped = (
                    line.replace("\\", "\\\\")
                    .replace("(", "\\(")
                    .replace(")", "\\)")
                )
                if idx == 0:
                    ops.append(f"({escaped}) Tj")
                else:
                    ops.append(f"T* ({escaped}) Tj")
            ops.append("ET")
            stream_data = "\n".join(ops).encode("latin-1", errors="replace")
            stream = DecodedStreamObject()
            stream.set_data(stream_data)
            page[NameObject("/Contents")] = writer._add_object(stream)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_docx_bytes(document_xml: str) -> bytes:
    """Create a minimal valid DOCX ZIP archive in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. PDF Extraction Tests (Multi-page, Headers/Footers, French, Incomplete)
# ---------------------------------------------------------------------------


def test_extract_multipage_pdf_preserves_pages_headings_and_strips_noise():
    """Multi-page PDF extracts per-page text, headings, and strips repeating headers/footers."""
    pdf_bytes = _build_pdf_bytes(
        [
            [
                "IIT Sfax - Brochure Officielle 2026",
                "1. Presentation Generale",
                "Bienvenue a l'Institut International de Technologie.",
                "Page 1 / 3",
            ],
            [
                "IIT Sfax - Brochure Officielle 2026",
                "CONDITIONS D'ADMISSION",
                "Baccalaureat scientifique ou equivalent requis.",
                "Page 2 / 3",
            ],
            [
                "IIT Sfax - Brochure Officielle 2026",
                "Frais de scolarite et calendrier",
                "Les dossiers sont ouverts pour la rentree.",
                "Page 3 / 3",
            ],
        ]
    )

    pages = extract_document_pages(pdf_bytes, "application/pdf", "brochure_iit.pdf")

    assert len(pages) == 3
    assert [p.page_number for p in pages] == [1, 2, 3]

    # Repeating header and Page X / 3 footer should be stripped
    for p in pages:
        assert "IIT Sfax - Brochure Officielle 2026" not in p.text
        assert "Page 1 / 3" not in p.text
        assert "Page 2 / 3" not in p.text
        assert "Page 3 / 3" not in p.text
        assert p.char_count == len(p.text) > 0
        assert p.source_format == "application/pdf"

    assert "1. Presentation Generale" in pages[0].detected_headings
    assert "CONDITIONS D'ADMISSION" in pages[1].detected_headings


def test_extract_pdf_flags_incomplete_when_some_pages_are_empty():
    """A multi-page PDF with an empty/scanned page flags a warning and sets is_incomplete=True."""
    pdf_bytes = _build_pdf_bytes(
        [
            ["1. Programme Genie Logiciel", "Contenu lisible sur la premiere page."],
            [],  # Simulated scanned/blank page with 0 text
        ]
    )

    result = extract_document(pdf_bytes, "application/pdf", "partial_scan.pdf")

    assert result.total_pages == 2
    assert result.pages[0].char_count > 0
    assert result.pages[0].warnings == []
    assert result.pages[1].char_count == 0
    assert "page_2_empty_or_scanned" in result.pages[1].warnings
    assert result.is_incomplete is True
    assert "page_2_empty_or_scanned" in result.warnings


def test_extract_pdf_unreadable_scanned_raises_error():
    """A PDF where all pages have 0 extractable characters raises DocumentExtractionError."""
    scanned_pdf = _build_pdf_bytes([[], []])

    with pytest.raises(DocumentExtractionError) as exc_info:
        extract_document_pages(scanned_pdf, "application/pdf", "scanned_only.pdf")

    assert exc_info.value.reason == "UNREADABLE_SCANNED_PDF"


def test_extract_empty_and_corrupted_pdfs_raise_clear_errors():
    """Empty files and corrupted PDFs fail gracefully with DocumentExtractionError."""
    with pytest.raises(DocumentExtractionError) as empty_exc:
        extract_document_pages(b"", "application/pdf", "empty.pdf")
    assert empty_exc.value.reason == "EMPTY_FILE"

    with pytest.raises(DocumentExtractionError) as bad_header_exc:
        extract_document_pages(b"not a pdf at all", "application/pdf", "fake.pdf")
    assert bad_header_exc.value.reason == "CORRUPTED_PDF"

    with pytest.raises(DocumentExtractionError) as corrupt_body_exc:
        extract_document_pages(b"%PDF-1.4\n%%%corrupted_stream_data", "application/pdf", "bad.pdf")
    assert corrupt_body_exc.value.reason == "CORRUPTED_PDF"


# ---------------------------------------------------------------------------
# 2. DOCX Extraction Tests
# ---------------------------------------------------------------------------


def test_extract_docx_preserves_headings_tables_french_and_arabic():
    """DOCX extraction preserves XML headings, paragraphs, tables, French accents, and Arabic."""
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        "<w:p><w:pPr><w:pStyle w:val=\"Heading1\"/></w:pPr>"
        "<w:r><w:t>Règlement d'Admission IIT</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>"
        "Éligibilité : Baccalauréat ou diplôme équivalent — شروط القبول."
        "</w:t></w:r></w:p>"
        "<w:tbl><w:tr>"
        "<w:tc><w:p><w:r><w:t>Filière</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Durée</w:t></w:r></w:p></w:tc>"
        "</w:tr><w:tr>"
        "<w:tc><w:p><w:r><w:t>Génie Logiciel</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>3 ans</w:t></w:r></w:p></w:tc>"
        "</w:tr></w:tbl>"
        "</w:body></w:document>"
    )
    docx_bytes = _build_docx_bytes(doc_xml)

    pages = extract_document_pages(docx_bytes, DOCX_MIME, "reglement.docx")

    assert len(pages) == 1
    page = pages[0]
    assert page.page_number == 1
    assert "Règlement d'Admission IIT" in page.detected_headings
    assert "Éligibilité : Baccalauréat ou diplôme équivalent — شروط القبول." in page.text
    assert "Filière | Durée" in page.text
    assert "Génie Logiciel | 3 ans" in page.text
    assert page.source_format == DOCX_MIME


def test_extract_corrupted_docx_raises_error():
    """Corrupted ZIP/DOCX raises DocumentExtractionError."""
    with pytest.raises(DocumentExtractionError) as exc_info:
        extract_document_pages(b"PK\x03\x04corrupted_zip", DOCX_MIME, "broken.docx")
    assert exc_info.value.reason == "CORRUPTED_DOCX"


# ---------------------------------------------------------------------------
# 3. Markdown & Plain-Text Extraction Tests (French, Arabic, Control Chars)
# ---------------------------------------------------------------------------


def test_extract_markdown_preserves_french_arabic_headings_and_strips_control_chars():
    """Markdown extraction preserves accents & Arabic script and strips control chars."""
    md_content = (
        "# Guide d'Orientation SmartCampus\r\n\r\n"
        "## 1. Filières d'Ingénierie (IIT)\r\n"
        "Formation accréditée avec stages en entreprise.\x07\x0b\ufffd\r\n\r\n"
        "## شروط القبول والتسجيل\r\n"
        "مرحبا بكم في المعهد الدولي للتكنولوجيا بصفاقس.\r\n"
    ).encode("utf-8")

    pages = extract_document_pages(md_content, "text/markdown", "guide.md")

    assert len(pages) == 1
    page = pages[0]
    assert page.page_number == 1
    assert page.detected_headings == [
        "Guide d'Orientation SmartCampus",
        "1. Filières d'Ingénierie (IIT)",
        "شروط القبول والتسجيل",
    ]
    assert "accréditée" in page.text
    assert "مرحبا بكم في المعهد الدولي للتكنولوجيا بصفاقس." in page.text
    assert "\x07" not in page.text
    assert "\x0b" not in page.text
    assert "\ufffd" not in page.text
    assert "\r" not in page.text


def test_extract_plain_text_by_extension_and_page_breaks():
    """Plain text supports extension fallback and form-feed page boundaries."""
    txt_bytes = (
        "Article 1 : Inscription\nDossier complet requis.\f"
        "Article 2 : Entretien\nConvocation envoyée."
    ).encode()

    pages = extract_document_pages(txt_bytes, None, "reglement.txt")

    assert len(pages) == 2
    assert pages[0].page_number == 1
    assert "Article 1 : Inscription" in pages[0].detected_headings
    assert pages[1].page_number == 2
    assert "Article 2 : Entretien" in pages[1].detected_headings


# ---------------------------------------------------------------------------
# 4. HTML & JSON FAQ Corpora Tests
# ---------------------------------------------------------------------------


def test_extract_html_strips_scripts_and_extracts_headings():
    """HTML extraction removes script/nav/footer noise and preserves headings + text."""
    html_bytes = (
        b"<html><head><script>alert('xss')</script></head><body>"
        b"<nav>Menu Accueil</nav>"
        b"<h1>Licence Business Administration (ISB)</h1>"
        b"<p>Programme bilingue en gestion et finance.</p>"
        b"<footer>Copyright 2026</footer>"
        b"</body></html>"
    )

    pages = extract_document_pages(html_bytes, "text/html", "isb_licence.html")

    assert len(pages) == 1
    assert "Licence Business Administration (ISB)" in pages[0].detected_headings
    assert "Programme bilingue en gestion et finance." in pages[0].text
    assert "alert('xss')" not in pages[0].text
    assert "Menu Accueil" not in pages[0].text


def test_extract_json_faq_corpus_and_invalid_json():
    """JSON FAQ corpora are formatted cleanly with questions detected as headings."""
    faq_payload = [
        {
            "category": "Admission",
            "question": "Comment déposer mon relevé de notes ?",
            "answer": "Connectez-vous puis téléversez votre relevé au format PDF ou image.",
        },
        {
            "category": "Langues",
            "question": "Puis-je poser mes questions en Derja ?",
            "answer": "Oui, VISION comprend le français, la Derja tunisienne et l'Arabizi.",
        },
    ]
    json_bytes = json.dumps(faq_payload, ensure_ascii=False).encode("utf-8")

    pages = extract_document_pages(json_bytes, "application/json", "faq.json")

    assert len(pages) == 1
    assert "Comment déposer mon relevé de notes ?" in pages[0].detected_headings
    assert "Puis-je poser mes questions en Derja ?" in pages[0].detected_headings
    assert "[Admission]" in pages[0].text

    with pytest.raises(DocumentExtractionError) as exc_info:
        extract_document_pages(b"{invalid_json", "application/json", "bad.json")
    assert exc_info.value.reason == "INVALID_JSON"


def test_extract_docx_zip_bomb_raises_docx_too_large(monkeypatch: pytest.MonkeyPatch):
    """DOCX with document.xml exceeding MAX_DOCX_XML_SIZE_BYTES raises DOCX_TOO_LARGE."""
    monkeypatch.setattr(
        "app.services.document_extractor_service.MAX_DOCX_XML_SIZE_BYTES", 50
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>A" * 100 + "</w:t></w:r></w:p></w:body></w:document>"
    )
    docx_bytes = _build_docx_bytes(doc_xml)
    with pytest.raises(DocumentExtractionError) as exc_info:
        extract_document_pages(docx_bytes, DOCX_MIME, "oversized.docx")
    assert exc_info.value.reason == "DOCX_TOO_LARGE"


def test_extract_markdown_strips_yaml_frontmatter_and_bold_headings():
    """Leading YAML frontmatter is stripped and surrounding bold stars are removed from headings."""
    md_with_frontmatter = (
        b"---\n"
        b"code: IIT-TEST\n"
        b"sha256: 1234567890abcdef1234567890abcdef\n"
        b"---\n\n"
        b"# Titre Principal\n\n"
        b"### **Institut International de Technologie**\n\n"
        b"Contenu officiel du document."
    )

    pages = extract_document_pages(md_with_frontmatter, "text/markdown", "test.md")
    assert len(pages) == 1
    page = pages[0]
    # Frontmatter must not be in page.text
    assert "code: IIT-TEST" not in page.text
    assert "sha256: 1234567890abcdef" not in page.text
    assert "---" not in page.text
    # sha256 should not be detected as a heading
    assert not any("sha256" in h for h in page.detected_headings)
    # Headings should be clean and bold stripped
    assert page.detected_headings == [
        "Titre Principal",
        "Institut International de Technologie",
    ]


def test_extract_real_corpus_markdown_file():
    """Real iit.tn markdown files have frontmatter cleanly stripped without sha256 heading."""
    from pathlib import Path

    corpus_file = Path("data/corpus/iit/a-propos.md")
    if not corpus_file.exists():
        pytest.skip("Corpus directory not available in this test environment")

    raw_bytes = corpus_file.read_bytes()
    pages = extract_document_pages(raw_bytes, "text/markdown", "a-propos.md")
    assert len(pages) == 1
    page = pages[0]

    assert "IIT-WEB-A-PROPOS" not in page.text
    assert not any("sha256" in h.lower() for h in page.detected_headings)
    assert not any("code:" in h.lower() for h in page.detected_headings)
    assert "Institut International de Technologie" in page.detected_headings



def test_extract_unsupported_format_raises_error():
    """Unrecognized MIME types or extensions raise DocumentExtractionError."""
    with pytest.raises(DocumentExtractionError) as exc_info:
        extract_document_pages(b"some binary data", "application/octet-stream", "unknown.xyz")
    assert exc_info.value.reason == "UNSUPPORTED_FORMAT"
