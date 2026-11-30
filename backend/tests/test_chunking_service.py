"""Unit tests for the semantic & recursive text chunking service."""

from __future__ import annotations

import pytest

from app.services.chunking_service import (
    ChunkingConfig,
    build_context_header,
    build_section_ref,
    chunk_extraction_result,
    chunk_pages,
    chunk_text,
    estimate_tokens,
    extract_program_codes,
)
from app.services.document_extractor_service import ExtractedPage, extract_document

# ---------------------------------------------------------------------------
# 1. Config Validation & Token Estimation
# ---------------------------------------------------------------------------


def test_chunking_config_validation():
    with pytest.raises(ValueError, match="chunk_size"):
        ChunkingConfig(chunk_size=0)
    with pytest.raises(ValueError, match="chunk_overlap"):
        ChunkingConfig(chunk_size=100, chunk_overlap=-1)
    with pytest.raises(ValueError, match="chunk_overlap"):
        ChunkingConfig(chunk_size=100, chunk_overlap=100)
    with pytest.raises(ValueError, match="min_chunk_tokens"):
        ChunkingConfig(chunk_size=100, chunk_overlap=10, min_chunk_tokens=-5)


def test_estimate_tokens_multilingual():
    assert estimate_tokens("") == 0
    assert estimate_tokens("   \n\t ") == 0

    fr_text = "L'Institut International de Technologie propose la filière GLID."
    ar_text = "شروط القبول في المعهد الدولي للتكنولوجيا لطلاب الباكالوريا التونسية."
    mixed_text = "Filière SDIA (الذكاء الاصطناعي وعلوم البيانات) à l'IIT."

    assert estimate_tokens(fr_text) >= 10
    assert estimate_tokens(ar_text) >= 10
    assert estimate_tokens(mixed_text) >= 10


def test_build_context_header_and_section_ref():
    header = build_context_header("iit", "Brochure 2026", "Cycle Ingénieur GLID")
    assert header == "[École: IIT | Document: Brochure 2026 | Section: Cycle Ingénieur GLID]"

    assert build_context_header("isb", "Guide ISB") == "[École: ISB | Document: Guide ISB]"
    assert build_context_header("isa", "Catalogue ISA", "Architecture") == (
        "[École: ISA | Document: Catalogue ISA | Section: Architecture]"
    )
    assert build_context_header("nau_common", "Règlement NAU") == (
        "[École: NAU | Document: Règlement NAU]"
    )

    long_title = "A" * 150
    ref = build_section_ref(long_title, 4)
    assert ref.startswith("p.4 — ")
    assert len(ref) <= 100


def test_extract_program_codes():
    text = "Nos filières phares sont GLID, SDIA et ARSI, ainsi que GLID en double diplôme."
    assert extract_program_codes(text) == ["GLID", "SDIA", "ARSI"]


# ---------------------------------------------------------------------------
# 2. Chunk Bounds, Overlap & Heading Preservation
# ---------------------------------------------------------------------------


def test_long_document_bounded_chunks_with_overlap():
    sentences = [
        (
            f"Paragraphe {i} : Le cycle ingénieur GLID à l'IIT forme des ingénieurs en génie "
            f"logiciel, architecture distribuée, cloud et intelligence décisionnelle pour le "
            f"marché tunisien et international."
        )
        for i in range(1, 35)
    ]
    md = "# Cycle Ingénieur GLID\n\n" + "\n\n".join(sentences)

    cfg = ChunkingConfig(chunk_size=180, chunk_overlap=30)
    chunks = chunk_text(
        md,
        school_code="iit",
        document_title="Brochure 2026",
        document_code="IIT-BROCHURE-2026",
        page_number=2,
        config=cfg,
    )

    assert len(chunks) >= 4
    for idx, ch in enumerate(chunks):
        assert ch.chunk_index == idx
        assert ch.school_code == "iit"
        assert ch.page_number == 2
        assert ch.section_title == "Cycle Ingénieur GLID"
        assert ch.content.startswith(
            "[École: IIT | Document: Brochure 2026 | Section: Cycle Ingénieur GLID]\n"
        )
        assert "GLID" in ch.program_codes
        # Bound check: allow small tolerance for atomic paragraph/sentence boundary
        assert ch.token_count <= cfg.chunk_size + 25
        # Verify rich metadata contract
        assert ch.metadata["chunk_index"] == idx
        assert ch.metadata["section_title"] == "Cycle Ingénieur GLID"
        assert ch.metadata["page_number"] == 2
        assert ch.metadata["token_count"] == ch.token_count
        assert ch.metadata["school_code"] == "iit"
        assert ch.metadata["document_code"] == "IIT-BROCHURE-2026"

        # Verify KnowledgeChunk ORM compatibility dict
        orm_dict = ch.to_knowledge_chunk_dict()
        assert orm_dict["chunk_index"] == idx
        assert orm_dict["token_count"] > 0
        assert orm_dict["section_ref"] == "p.2 — Cycle Ingénieur GLID"

    # Verify overlap between consecutive chunks inside the same section
    overlap_found = False
    for prev_ch, next_ch in zip(chunks, chunks[1:], strict=False):
        prev_tail_words = set(prev_ch.raw_content.split()[-20:])
        next_head_words = set(next_ch.raw_content.split()[:25])
        if len(prev_tail_words & next_head_words) >= 5:
            overlap_found = True
            break
    assert overlap_found, "Expected overlapping context between consecutive intra-section chunks"


def test_heading_preservation_and_section_transitions():
    md = (
        "# Cycle Ingénieur GLID\n\n"
        "La filière GLID couvre le génie logiciel et l'informatique décisionnelle.\n\n"
        "## Filière SDIA\n\n"
        "La filière SDIA est spécialisée en science des données et intelligence artificielle.\n\n"
        "## Filière ARSI\n\n"
        "La filière ARSI forme aux réseaux, systèmes et cybersécurité.\n"
    )

    chunks = chunk_text(
        md,
        school_code="IIT",
        document_title="Guide Filières 2026",
        config=ChunkingConfig(chunk_size=450, chunk_overlap=50),
    )

    assert len(chunks) == 3
    assert chunks[0].section_title == "Cycle Ingénieur GLID"
    assert chunks[0].program_codes == ["GLID"]
    assert "GLID" in chunks[0].context_header

    assert chunks[1].section_title == "Filière SDIA"
    assert chunks[1].program_codes == ["SDIA"]

    assert chunks[2].section_title == "Filière ARSI"
    assert chunks[2].program_codes == ["ARSI"]


# ---------------------------------------------------------------------------
# 3. Table Preservation (Never Cut a Table Row in Half)
# ---------------------------------------------------------------------------


def test_table_rows_never_cut_and_header_repeated_on_split():
    header = "| Filière | Code | Durée | Diplôme |\n| --- | --- | --- | --- |"
    rows = [
        f"| Génie Logiciel Parcours {i} | GLID | 3 ans | Diplôme National d'Ingénieur |"
        for i in range(1, 25)
    ]
    md = "## Tableau des Filières IIT\n\n" + header + "\n" + "\n".join(rows)

    chunks = chunk_text(
        md,
        school_code="iit",
        document_title="Catalogue 2026",
        config=ChunkingConfig(chunk_size=180, chunk_overlap=25),
    )

    assert len(chunks) >= 2
    for ch in chunks:
        assert ch.has_table is True
        # Every continuation chunk of a split table must repeat the table header
        assert "| Filière | Code | Durée | Diplôme |" in ch.raw_content
        assert "| --- | --- | --- | --- |" in ch.raw_content
        # Every pipe line must be a complete row (starts and ends with '|')
        for line in ch.raw_content.splitlines():
            if "|" in line:
                assert line.strip().startswith("|")
                assert line.strip().endswith("|")


# ---------------------------------------------------------------------------
# 4. Prerequisite Rules Preservation
# ---------------------------------------------------------------------------


def test_prerequisite_rules_kept_atomic():
    expected_rules = [
        "- Bac Mathématiques ou Sciences Expérimentales requis pour le cycle préparatoire.",
        "- Bac Sciences de l'Informatique accepté pour la Licence Informatique et GLID.",
        "- Admission parallèle en 1ère année cycle ingénieur pour les diplômés Licence.",
        "- Entretien de motivation obligatoire avec le responsable pédagogique de l'école.",
    ]
    md = "## Conditions d'admission\n\n" + "\n".join(expected_rules) + "\n"
    chunks = chunk_text(
        md,
        school_code="iit",
        document_title="Règlement Admission 2026",
        config=ChunkingConfig(chunk_size=110, chunk_overlap=15),
    )

    assert len(chunks) >= 1
    joined_all = "\n".join(ch.raw_content for ch in chunks)
    for rule in expected_rules:
        assert rule in joined_all
        # Verify each complete rule appears intact in at least one single chunk
        assert any(rule in ch.raw_content for ch in chunks), f"Rule was split: {rule}"


# ---------------------------------------------------------------------------
# 5. Edge Cases: Short Text, Empty Text, Arabic/French Bilingual, Multi-Page
# ---------------------------------------------------------------------------


def test_empty_and_short_text_edge_cases():
    assert chunk_text("", school_code="iit", document_title="Vide") == []
    assert chunk_text("   \n\n  ", school_code="iit", document_title="Vide") == []
    assert chunk_pages([], school_code="iit", document_title="Vide") == []

    short = "L'ISB propose des licences et mastères en gestion et finance."
    chunks = chunk_text(short, school_code="isb", document_title="Fiche ISB")
    assert len(chunks) == 1
    assert chunks[0].chunk_index == 0
    assert chunks[0].school_code == "isb"
    assert chunks[0].page_number == 1
    assert chunks[0].token_count > 0
    assert short in chunks[0].content


def test_arabic_and_french_bilingual_document():
    bilingual_md = (
        "# شروط القبول والتسجيل\n\n"
        "يوفر المعهد الدولي للتكنولوجيا (IIT) تكويناً هندسياً معتمداً في عدة اختصاصات.\n\n"
        "يمكن للطلبة الحاصلين على شهادة الباكالوريا التونسية التسجيل في المرحلة التحضيرية "
        "أو في الإجازة التطبيقية في الإعلامية (GLID / SDIA).\n\n"
        "## الفروع المتاحة - Filières disponibles\n\n"
        "- هندسة البرمجيات (GLID): تكوين متكامل في تطوير الأنظمة.\n"
        "- علم البيانات والذكاء الاصطناعي (SDIA): مشاريع تطبيقية وشراكات صناعية.\n"
    )
    chunks = chunk_text(
        bilingual_md,
        school_code="iit",
        document_title="دليل الطالب 2026",
        config=ChunkingConfig(chunk_size=140, chunk_overlap=20),
    )

    assert len(chunks) >= 2
    assert any("شروط القبول والتسجيل" in (ch.section_title or "") for ch in chunks)
    assert any("GLID" in ch.program_codes for ch in chunks)
    assert any("SDIA" in ch.program_codes for ch in chunks)
    # Verify Arabic script is preserved intact without corruption
    assert any("المعهد الدولي للتكنولوجيا" in ch.content for ch in chunks)


def test_multipage_extraction_integration_preserves_page_numbers():
    raw_md = (
        "# Présentation ISA\n\n"
        "L'International School of Architecture (ISA) forme des architectes à Sfax.\n"
        "\f"
        "## Programme Architecture\n\n"
        "Le cursus dure 5 ans plus 1 année de stage professionnel et mémoire.\n"
        "\f"
        "## Frais et Bourses\n\n"
        "Les modalités de paiement sont disponibles auprès du service financier ISA.\n"
    ).encode()

    extraction = extract_document(raw_md, content_type="text/markdown", filename="isa_guide.md")
    chunks = chunk_extraction_result(
        extraction,
        school_code="isa",
        document_title="Guide ISA 2026",
        document_code="ISA-GUIDE-2026",
        extra_metadata={"category": "brochure"},
    )

    assert len(chunks) == 3
    assert [c.page_number for c in chunks] == [1, 2, 3]
    assert chunks[0].section_title == "Présentation ISA"
    assert chunks[1].section_title == "Programme Architecture"
    assert chunks[2].section_title == "Frais et Bourses"
    assert chunks[0].metadata["source_format"] == "text/markdown"
    assert chunks[0].metadata["category"] == "brochure"


def test_custom_token_estimator_and_disabled_header():
    pages = [
        ExtractedPage(
            page_number=1,
            text="Un deux trois quatre cinq six sept huit neuf dix.",
            char_count=49,
        )
    ]
    cfg = ChunkingConfig(
        chunk_size=50,
        chunk_overlap=5,
        include_context_header=False,
        token_estimator=lambda s: len(s.split()),
    )
    chunks = chunk_pages(pages, school_code="iit", document_title="Test", config=cfg)
    assert len(chunks) == 1
    assert chunks[0].context_header == ""
    assert chunks[0].token_count == 10


def test_consecutive_headings_without_body_stay_bounded():
    """Back-to-back headings without body paragraphs must never produce an unbounded chunk."""
    headings = [f"#### Partenaire Entrepreneurial Numéro {i} — Startup IIT" for i in range(1, 120)]
    md = (
        "# Nos étudiants entrepreneurs\n\n"
        + "\n\n".join(headings)
        + "\n\nUn paragraphe final décrivant l'accompagnement entrepreneurial à l'IIT."
    )

    cfg = ChunkingConfig(chunk_size=180, chunk_overlap=25)
    chunks = chunk_text(
        md,
        school_code="iit",
        document_title="Nos étudiants entrepreneurs",
        config=cfg,
    )

    assert len(chunks) >= 5
    for ch in chunks:
        assert ch.token_count <= cfg.chunk_size + 15, (
            f"Chunk {ch.chunk_index} exceeded budget: {ch.token_count} > {cfg.chunk_size}"
        )
    # Final body paragraph must still be preserved with its immediately preceding heading
    assert "accompagnement entrepreneurial" in chunks[-1].content
    assert "Numéro 119" in chunks[-1].content

