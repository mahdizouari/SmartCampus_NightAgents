"""Schema and corpus-alignment validation tests for SA-65 RAG evaluation dataset."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.seed_db import PROGRAMS

DATA_DIR = Path(__file__).resolve().parent / "data"
DATASET_PATH = DATA_DIR / "rag_evaluation_dataset.json"
CORPUS_MANIFEST_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "corpus" / "iit" / "manifest.json"
)

REQUIRED_FIELDS = {
    "id",
    "query",
    "language_group",
    "topic",
    "expected_school",
    "expected_source_doc",
    "gold_document_ids",
    "gold_passage_snippet",
    "gold_keywords",
    "is_out_of_corpus_trap",
}

VALID_LANGUAGE_GROUPS = {"french", "fusha", "derja", "arabizi"}
VALID_SCHOOLS = {"iit", "isb", "isa", "all", "none"}


def _load_dataset() -> list[dict]:
    assert DATASET_PATH.exists(), f"Missing RAG evaluation dataset: {DATASET_PATH}"
    data = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, list) and len(data) >= 30
    return data


def test_rag_dataset_schema_and_types():
    """Every entry in rag_evaluation_dataset.json has valid required fields and types."""
    entries = _load_dataset()
    seen_ids: set[str] = set()
    seen_queries: set[str] = set()

    for entry in entries:
        missing = REQUIRED_FIELDS - set(entry.keys())
        assert not missing, f"Entry {entry.get('id')} missing fields: {missing}"

        entry_id = entry["id"]
        assert isinstance(entry_id, str) and entry_id.strip()
        assert entry_id not in seen_ids, f"Duplicate entry id: {entry_id}"
        seen_ids.add(entry_id)

        query = entry["query"]
        assert isinstance(query, str) and len(query.strip()) >= 10
        assert query not in seen_queries, f"Duplicate query in {entry_id}"
        seen_queries.add(query)

        assert entry["language_group"] in VALID_LANGUAGE_GROUPS, (
            f"Invalid language_group in {entry_id}: {entry['language_group']}"
        )
        assert entry["expected_school"] in VALID_SCHOOLS, (
            f"Invalid expected_school in {entry_id}: {entry['expected_school']}"
        )
        assert isinstance(entry["is_out_of_corpus_trap"], bool)
        assert isinstance(entry["gold_document_ids"], list)
        snippet = entry["gold_passage_snippet"]
        assert isinstance(snippet, str) and len(snippet.strip()) >= 15
        assert isinstance(entry["gold_keywords"], list) and len(entry["gold_keywords"]) >= 1
        assert all(isinstance(kw, str) and kw.strip() for kw in entry["gold_keywords"])

        if entry["is_out_of_corpus_trap"]:
            assert entry["expected_source_doc"] is None, (
                f"Out-of-corpus trap {entry_id} must have expected_source_doc=None"
            )
            assert entry["gold_document_ids"] == [], (
                f"Out-of-corpus trap {entry_id} must have empty gold_document_ids"
            )
            assert entry["expected_school"] == "none", (
                f"Out-of-corpus trap {entry_id} must have expected_school='none'"
            )
        else:
            assert entry["expected_source_doc"], (
                f"In-corpus entry {entry_id} must specify expected_source_doc"
            )
            assert len(entry["gold_document_ids"]) >= 1, (
                f"In-corpus entry {entry_id} must list at least one gold_document_id"
            )


def test_rag_dataset_covers_all_schools_languages_topics_and_traps():
    """Dataset covers IIT/ISB/ISA, FR/Fusha/Derja/Arabizi, core topics, and out-of-corpus traps."""
    entries = _load_dataset()

    schools = {e["expected_school"] for e in entries}
    assert {"iit", "isb", "isa"}.issubset(schools)

    languages = {e["language_group"] for e in entries}
    assert languages == VALID_LANGUAGE_GROUPS

    topics = {e["topic"] for e in entries}
    assert {"formations", "prerequis", "admissions", "tarifs"}.issubset(topics)

    traps = [e for e in entries if e["is_out_of_corpus_trap"]]
    assert len(traps) >= 5, "Dataset must include at least 5 out-of-corpus trap cases"


def test_rag_dataset_references_align_with_corpus_and_seeded_catalog():
    """All corpus doc codes and seeded program references exist in the repository."""
    entries = _load_dataset()

    manifest = json.loads(CORPUS_MANIFEST_PATH.read_text(encoding="utf-8"))
    corpus_codes = {doc["code"] for doc in manifest["documents"]}
    seeded_program_codes = {prog["code"] for prog in PROGRAMS}

    for entry in entries:
        refs = list(entry["gold_document_ids"])
        if entry["expected_source_doc"]:
            refs.append(entry["expected_source_doc"])

        for ref in refs:
            if ref.startswith("IIT-WEB-"):
                assert ref in corpus_codes, (
                    f"{entry['id']} references unknown corpus doc '{ref}'"
                )
            elif ref.startswith("core.program:") or ref.startswith("core.program_prerequisite:"):
                prog_code = ref.split(":", 1)[1]
                assert prog_code in seeded_program_codes, (
                    f"{entry['id']} references unknown seeded program '{prog_code}'"
                )
            elif ref == "core.program_fee:2026-2027":
                # Seeded fee schedule for ISB / general NAU programs lacking a scraped brochure
                assert entry["expected_school"] in {"isb", "all"}, (
                    f"{entry['id']} should use scraped iit.tn fees instead of seed placeholder"
                )
            else:
                raise AssertionError(
                    f"Unrecognized reference prefix in {entry['id']}: '{ref}'"
                )
