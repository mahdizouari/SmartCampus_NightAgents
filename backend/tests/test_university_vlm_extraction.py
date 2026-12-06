"""Unit, API & field-level accuracy tests for Bonus-S2-1 (#84): University VLM Extraction.

Covers:
1. Diploma stage & category normalization (L1, L2, L3, LICENCE, DUT, PREPA_1, PREPA_2, M1)
2. University subject normalization (Algorithmique, Bases de données, Réseaux, Mathématiques,
   Gestion, Comptabilité, Big Data & IA, Stage / PFE, etc.) & Arabic aliases
3. ECTS credits validation (0–180 bounds, stage ceilings, credits_total, subject-sum cross-check)
4. Offline digital PDF university parser (L1 Info, L2/DUT Gestion, L3 ISIMS Sfax, Prépa MP2)
5. Real anonymized ISIMS Sfax L3 binary PDF (`releve_licence_l3_isims_sfax_anonymized.pdf`)
   with INPDP PII redaction & Rattrapage grade selection
6. New REST endpoints (`POST /api/v1/documents/extract-university-transcript`,
   `POST /api/v1/documents/extract-transcript`) + RBAC + Bonus-2 profile sync integration
7. Field-level accuracy evaluation on anonymized Bac & L3 gold annotations
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import create_access_token
from app.main import app
from app.schemas.transcript import ExtractedSubjectGrade
from app.services.vlm_transcript_service import (
    normalize_diploma_stage,
    normalize_university_subject,
    sanitize_student_name_inpdp,
    validate_university_ects,
)
from scripts.evaluate_vlm_accuracy import (
    GOLD_BAC_SFAX_2021,
    GOLD_LICENCE_L3_ISIMS_SFAX_2024,
    build_offline_isims_l3_digital_pdf,
    evaluate_extraction_against_gold,
)
from tests.test_transcript_profile_sync import FakeTranscriptProfileAsyncSession, _seed_candidate
from tests.test_vlm_transcript import (
    REAL_BAC_PDF,
    REAL_LICENCE_ISIMS_PDF,
    _build_in_memory_digital_pdf,
    _student_headers,
)


def _mock_vlm_response(payload: dict, *, model: str = "qwen/qwen3.8-27b") -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "model": model,
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(payload, ensure_ascii=False),
                }
            }
        ],
    }
    return mock_resp


# ---------------------------------------------------------------------------
# 1. Stage Normalization, Subject Normalization & INPDP PII Unit Tests
# ---------------------------------------------------------------------------


def test_normalize_diploma_stage_all_university_tracks_and_footnote_safety():
    assert normalize_diploma_stage("L1") == ("L1", "LICENCE")
    assert normalize_diploma_stage("Première année", program_title="Licence Info") == (
        "L1",
        "LICENCE",
    )
    assert normalize_diploma_stage("L2") == ("L2", "LICENCE")
    assert normalize_diploma_stage("DUT", program_title="DUT Informatique") == ("L2", "DUT")
    assert normalize_diploma_stage("L3") == ("L3", "LICENCE")
    assert normalize_diploma_stage("LICENCE") == ("L3", "LICENCE")
    assert normalize_diploma_stage("Troisième année", program_title="Licence Big Data") == (
        "L3",
        "LICENCE",
    )
    assert normalize_diploma_stage("PREPA_1") == ("PREPA_1", "PREPA")
    assert normalize_diploma_stage("MP1") == ("PREPA_1", "PREPA")
    assert normalize_diploma_stage("PREPA") == ("PREPA_2", "PREPA")
    assert normalize_diploma_stage("Cycle Préparatoire PC2") == ("PREPA_2", "PREPA")
    assert normalize_diploma_stage("M1") == ("M1", "MASTER")
    assert normalize_diploma_stage("BAC", document_type="RELEVE_BAC") == ("BAC", "BAC")

    # Word "préparation" in a Licence footnote must NEVER misclassify L3 as PREPA
    stage, cat = normalize_diploma_stage(
        "Troisième année",
        program_title="Licence en Sciences de l'Informatique",
        text_hint="Module de préparation aux certifications professionnelles",
    )
    assert (stage, cat) == ("L3", "LICENCE")


def test_normalize_university_subject_all_required_domains_and_arabic():
    cases = [
        ("Algorithmique et Structures de Données", "Algorithmique"),
        ("Programmation Orientée Objet (Java)", "Algorithmique"),
        ("خوارزميات وبرمجة", "Algorithmique"),
        ("Bases de données NoSQL", "Bases de données"),
        ("Entrepôts de données", "Bases de données"),
        ("SGBD Avancé & SQL", "Bases de données"),
        ("قواعد البيانات", "Bases de données"),
        ("Réseaux Informatiques & Routage", "Réseaux"),
        ("Administration Réseaux TCP/IP", "Réseaux"),
        ("شبكات الحاسوب", "Réseaux"),
        ("Algèbre Linéaire et Analyse", "Mathématiques"),
        ("Probabilités et Statistiques", "Mathématiques"),
        ("Contrôle de Gestion", "Gestion"),
        ("Management Stratégique & Entrepreneuriat", "Gestion"),
        ("Comptabilité Générale et Analytique", "Comptabilité"),
        ("Audit et Fiscalité", "Comptabilité"),
        ("SI Décisionnels", "Big Data & IA"),
        ("Technologies avancées Big Data", "Big Data & IA"),
        ("UOPS1-ADBD", "Big Data & IA"),
        ("Framework de développement web", "Développement Logiciel & Web"),
        ("Tests de logiciels (Certification ISTQB)", "Développement Logiciel & Web"),
        ("La cybercriminalité", "Systèmes & Cybersécurité"),
        ("Stage de fin d'études", "Stage / PFE"),
        ("Unités transversales", "Langues & Communication"),
    ]
    for raw, expected in cases:
        assert normalize_university_subject(raw) == expected, f"Mismatch for {raw!r}"


def test_inpdp_student_name_sanitization():
    assert sanitize_student_name_inpdp("Ahmed Ben Ali", redact_pii=True) == (None, True)
    assert sanitize_student_name_inpdp("[ANONYMISE]", redact_pii=False) == (None, True)
    assert sanitize_student_name_inpdp("CIN 12345678", redact_pii=False) == (None, True)
    assert sanitize_student_name_inpdp("******", redact_pii=False) == (None, True)


# ---------------------------------------------------------------------------
# 2. ECTS Validation Unit Tests (0–180 Bounds, Ceilings & Cross-Sums)
# ---------------------------------------------------------------------------


def test_validate_university_ects_valid_and_inferred_cases():
    isims_subjects = [
        ExtractedSubjectGrade(
            name="SI Décisionnels",
            grade=9.52,
            coefficient=3.0,
            credits_acquired=3.0,
            confidence=0.96,
        ),
        ExtractedSubjectGrade(
            name="Big Data Tech",
            grade=10.19,
            coefficient=3.0,
            credits_acquired=6.0,
            confidence=0.96,
        ),
        ExtractedSubjectGrade(
            name="Unités transversales",
            grade=10.0,
            coefficient=3.0,
            credits_acquired=6.0,
            confidence=0.96,
        ),
        ExtractedSubjectGrade(
            name="Techniques Big Data",
            grade=11.85,
            coefficient=3.0,
            credits_acquired=6.0,
            confidence=0.96,
        ),
        ExtractedSubjectGrade(
            name="UOPS1-ADBD", grade=8.88, coefficient=3.0, credits_acquired=2.0, confidence=0.96
        ),
        ExtractedSubjectGrade(
            name="Stage de fin d'études",
            grade=15.87,
            coefficient=15.0,
            credits_acquired=30.0,
            confidence=0.98,
        ),
    ]

    # Exact match: 53/60 on L3 (sum = 53)
    res_ok = validate_university_ects(
        raw_credits_acquired=53,
        raw_credits_total=60,
        diploma_stage="L3",
        subjects=isims_subjects,
    )
    assert res_ok.is_valid is True
    assert res_ok.discrepancy_detected is False
    assert res_ok.credits_acquired == 53.0
    assert res_ok.credits_total == 60.0
    assert res_ok.sum_of_subject_credits == 53.0

    # Cumulative 180/180 valid on L3
    res_cumul = validate_university_ects(
        raw_credits_acquired=180,
        raw_credits_total=180,
        diploma_stage="L3",
        subjects=[],
    )
    assert res_cumul.is_valid is True
    assert res_cumul.credits_acquired == 180.0

    # Missing printed total -> inferred from UE sum (53)
    res_inf = validate_university_ects(
        raw_credits_acquired=None,
        raw_credits_total=60,
        diploma_stage="L3",
        subjects=isims_subjects,
    )
    assert res_inf.is_valid is True
    assert res_inf.credits_acquired == 53.0
    assert any("Inferred" in n for n in res_inf.validation_notes)


def test_validate_university_ects_rejects_out_of_range_and_inconsistent_sums():
    # Out-of-range > 180 and negative < 0
    res_over = validate_university_ects(
        raw_credits_acquired=210,
        raw_credits_total=180,
        diploma_stage="L3",
        subjects=[],
    )
    assert res_over.is_valid is False
    assert res_over.discrepancy_detected is True
    assert res_over.credits_acquired is None

    res_neg = validate_university_ects(
        raw_credits_acquired=-10,
        raw_credits_total=60,
        diploma_stage="L1",
        subjects=[],
    )
    assert res_neg.is_valid is False
    assert res_neg.discrepancy_detected is True

    # Exceeds credits_total (64 > 60)
    res_exceed_total = validate_university_ects(
        raw_credits_acquired=64,
        raw_credits_total=60,
        diploma_stage="L3",
        subjects=[],
    )
    assert res_exceed_total.is_valid is False
    assert res_exceed_total.discrepancy_detected is True

    # Exceeds L1 stage ceiling (75 > 60)
    res_l1_cap = validate_university_ects(
        raw_credits_acquired=75,
        raw_credits_total=None,
        diploma_stage="L1",
        subjects=[],
    )
    assert res_l1_cap.is_valid is False
    assert res_l1_cap.discrepancy_detected is True

    # Sum of UE credits (40) mismatches printed total (58)
    subjs = [
        ExtractedSubjectGrade(
            name="Algo", grade=14.0, coefficient=3.0, credits_acquired=20.0, confidence=0.95
        ),
        ExtractedSubjectGrade(
            name="BDD", grade=13.0, coefficient=3.0, credits_acquired=20.0, confidence=0.95
        ),
    ]
    res_sum_mismatch = validate_university_ects(
        raw_credits_acquired=58,
        raw_credits_total=60,
        diploma_stage="L1",
        subjects=subjs,
    )
    assert res_sum_mismatch.is_valid is False
    assert res_sum_mismatch.discrepancy_detected is True


# ---------------------------------------------------------------------------
# 3. Offline Digital PDF Parser for L1 / L2-DUT / L3-ISIMS / Prépa
# ---------------------------------------------------------------------------


def test_offline_digital_pdf_parser_isims_l3_rattrapage_and_semesters(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Offline PDF parser accurately parses ISIMS L3 Rattrapage, 53/60 ECTS, S1/S2 & 12.98 avg."""
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "VLM_FALLBACK_TO_LOCAL_PARSER", True)

    isims_digital = build_offline_isims_l3_digital_pdf()
    resp = client.post(
        "/api/v1/documents/extract-university-transcript",
        headers=_student_headers(),
        files={"file": ("isims_l3_digital.pdf", isims_digital, "application/pdf")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["extraction_source"] == "pdf_text_parser"
    assert body["model_used"] == "smartcampus-pdf-university-parser-v2"
    assert body["document_type"] == "RELEVE_UNIVERSITAIRE"
    assert body["diploma_stage"] == "L3"
    assert body["diploma_category"] == "LICENCE"
    assert "Big Data" in (body["program_title"] or "")
    assert body["session_year"] == "2023-2024"
    assert body["session_type"] == "Rattrapage"
    assert body["governorate"] == "Sfax"
    assert body["student_name"] is None
    assert body["pii_redacted"] is True
    assert body["general_average"] == pytest.approx(12.98)
    assert body["calculated_average"] == pytest.approx(12.98)
    assert body["credits_acquired"] == pytest.approx(53.0)
    assert body["credits_total"] == pytest.approx(60.0)
    assert body["ects_validation"]["is_valid"] is True
    assert body["ects_validation"]["sum_of_subject_credits"] == pytest.approx(53.0)
    assert body["mention"] == "Assez Bien"
    assert body["jury_decision"] == "Admis"
    assert body["discrepancy_detected"] is False
    assert body["needs_manual_review"] is False

    # Verify S1 & S2 semester averages computed cleanly from UEs
    sem_by_code = {s["semester"]: s for s in body["semester_averages"]}
    assert sem_by_code["S1"]["average"] == pytest.approx(10.09)
    assert sem_by_code["S1"]["credits_acquired"] == pytest.approx(23.0)
    assert sem_by_code["S2"]["average"] == pytest.approx(15.87)
    assert sem_by_code["S2"]["credits_acquired"] == pytest.approx(30.0)

    # Verify SI Decisionnels picked Rattrapage (9.52, 3 ECTS) over Principale (8.36, 0 ECTS)
    si_dec = next(s for s in body["subjects"] if "SI Decisionnels" in s["name"])
    assert si_dec["grade"] == pytest.approx(9.52)
    assert si_dec["credits_acquired"] == pytest.approx(3.0)
    assert si_dec["session_used"] == "Rattrapage"
    assert si_dec["normalized_subject"] == "Big Data & IA"
    assert "Big Data & IA" in body["key_technical_modules"]
    assert "Stage / PFE" in body["key_technical_modules"]


def test_offline_digital_pdf_parser_dut_gestion_and_prepa_mp2_via_unified_endpoint(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Unified /extract-transcript auto-detects DUT Gestion & Prépa MP2 digital PDFs offline."""
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "VLM_FALLBACK_TO_LOCAL_PARSER", True)

    dut_pdf = _build_in_memory_digital_pdf(
        [
            "RELEVE DE NOTES - 2024 - 2025",
            "ISET de Sfax",
            "Nom et Prenom : Amira Tounsi",
            "Diplome : DUT Gestion des Entreprises et Comptabilite",
            "Niveau d'etude : Deuxieme annee",
            "Semestre : 1",
            "Comptabilite Generale | 4 | 6 | 15.00 | 6",
            "Controle de Gestion | 4 | 6 | 14.00 | 6",
            "Analyse Financiere | 2 | 4 | 13.00 | 4",
            "Moyenne generale : 14.20",
            "Credits Acquis : 16 / 60",
            "Mention : BIEN",
            "Decision de Jury : Admis",
        ]
    )
    r_dut = client.post(
        "/api/v1/documents/extract-transcript",
        headers=_student_headers(),
        files={"file": ("dut_gestion.pdf", dut_pdf, "application/pdf")},
    )
    assert r_dut.status_code == 200, r_dut.text
    b_dut = r_dut.json()
    assert b_dut["document_type"] == "RELEVE_UNIVERSITAIRE"
    assert b_dut["diploma_stage"] == "L2"
    assert b_dut["diploma_category"] == "DUT"
    assert b_dut["student_name"] is None  # INPDP redacted even if printed in digital PDF
    assert b_dut["pii_redacted"] is True
    assert b_dut["general_average"] == pytest.approx(14.20)
    assert b_dut["credits_acquired"] == pytest.approx(16.0)
    assert b_dut["credits_total"] == pytest.approx(60.0)
    norm_mods = {s["normalized_subject"] for s in b_dut["subjects"]}
    assert "Comptabilité" in norm_mods
    assert "Gestion" in norm_mods

    prepa_pdf = _build_in_memory_digital_pdf(
        [
            "RELEVE DE NOTES - 2025 - 2026",
            "IPEI Sfax",
            "Filiere : Cycle Preparatoire Scientifique MP2",
            "Niveau : Prepa 2",
            "Algebre Lineaire | 4 | 15.50",
            "Analyse Numerique | 4 | 14.50",
            "Algorithmique et Structures de Donnees | 2 | 16.00",
            "Thermodynamique | 2 | 13.00",
            "Moyenne annuelle : 14.83",
            "Mention : BIEN",
            "Decision de Jury : Admis au Concours National",
        ]
    )
    r_prepa = client.post(
        "/api/v1/documents/extract-transcript",
        headers=_student_headers(),
        files={"file": ("prepa_mp2.pdf", prepa_pdf, "application/pdf")},
        data={"transcript_type": "university"},
    )
    assert r_prepa.status_code == 200, r_prepa.text
    b_prepa = r_prepa.json()
    assert b_prepa["document_type"] == "RELEVE_UNIVERSITAIRE"
    assert b_prepa["diploma_stage"] == "PREPA_2"
    assert b_prepa["diploma_category"] == "PREPA"
    assert b_prepa["general_average"] == pytest.approx(14.83)
    assert b_prepa["calculated_average"] == pytest.approx(14.83)
    prepa_cats = {s["normalized_subject"] for s in b_prepa["subjects"]}
    assert {"Mathématiques", "Algorithmique", "Physique & Sciences de l'Ingénieur"} <= prepa_cats


# ---------------------------------------------------------------------------
# 4. Real Anonymized ISIMS Sfax L3 Fixture + Confidence Scoring + RBAC
# ---------------------------------------------------------------------------


def test_real_anonymized_isims_l3_fixture_university_endpoint_and_confidence_scoring(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify real binary ISIMS L3 PDF on /extract-university-transcript with INPDP protection."""
    assert REAL_LICENCE_ISIMS_PDF.exists()
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "test-vlm-key")
    monkeypatch.setattr(settings, "VLM_MODEL", "qwen/qwen3.8-27b")

    # Notice: NO bac_section confidence supplied (not applicable on university transcripts!)
    # and a simulated PII placeholder in student_name that MUST be scrubbed by INPDP guard.
    isims_vlm_json = {
        "document_type": "RELEVE_UNIVERSITAIRE",
        "diploma_stage": "Troisième année",
        "diploma_category": "LICENCE",
        "bac_section": None,
        "program_title": (
            'Licence en Science de l\'Informatique "Computer Science" : '
            "Big Data et Analyse de Données"
        ),
        "session_year": "2023-2024",
        "session_type": "Rattrapage",
        "student_name": "[ANONYMISE]",
        "institution": "Institut Supérieur d'Informatique et de Multimédia de Sfax",
        "governorate": "Sfax",
        "general_average": 12.98,
        "credits_acquired": 53,
        "credits_total": 60,
        "mention": "ASSEZ BIEN",
        "jury_decision": "Admis",
        "subjects": [
            {
                "name": "SI Décisionnels",
                "semester": "S1",
                "grade": 9.52,
                "coefficient": 3.0,
                "credits_acquired": 3,
                "credits_possible": 6,
                "session_used": "Rattrapage",
                "confidence": 0.96,
            },
            {
                "name": "Technologies avancées Big Data",
                "semester": "S1",
                "grade": 10.19,
                "coefficient": 3.0,
                "credits_acquired": 6,
                "credits_possible": 6,
                "session_used": "Principale",
                "confidence": 0.97,
            },
            {
                "name": "Unités transversales",
                "semester": "S1",
                "grade": 10.0,
                "coefficient": 3.0,
                "credits_acquired": 6,
                "credits_possible": 6,
                "session_used": "Principale",
                "confidence": 0.97,
            },
            {
                "name": "Techniques avancées Big Data",
                "semester": "S1",
                "grade": 11.85,
                "coefficient": 3.0,
                "credits_acquired": 6,
                "credits_possible": 6,
                "session_used": "Principale",
                "confidence": 0.96,
            },
            {
                "name": "UOPS1-ADBD",
                "semester": "S1",
                "grade": 8.88,
                "coefficient": 3.0,
                "credits_acquired": 2,
                "credits_possible": 6,
                "session_used": "Principale",
                "confidence": 0.95,
            },
            {
                "name": "Stage de fin d'études",
                "semester": "S2",
                "grade": 15.87,
                "coefficient": 15.0,
                "credits_acquired": 30,
                "credits_possible": 30,
                "session_used": "Principale",
                "confidence": 0.98,
            },
        ],
        "field_confidences": {
            "diploma_stage": 0.98,
            "program_title": 0.97,
            "session_year": 0.99,
            "general_average": 0.99,
            "credits_acquired": 0.98,
            "institution": 0.97,
        },
    }

    mock_resp = _mock_vlm_response(isims_vlm_json)
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_resp)) as m_post:
        resp = client.post(
            "/api/v1/documents/extract-university-transcript",
            headers=_student_headers(),
            files={
                "file": (
                    REAL_LICENCE_ISIMS_PDF.name,
                    REAL_LICENCE_ISIMS_PDF.read_bytes(),
                    "application/pdf",
                )
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Must NOT penalize min_confidence for omitted bac_section on university transcript
    assert body["min_confidence"] == pytest.approx(0.95)
    assert body["low_confidence_fields"] == []
    assert body["needs_manual_review"] is False
    assert body["student_name"] is None
    assert body["pii_redacted"] is True
    assert body["diploma_stage"] == "L3"
    assert body["diploma_category"] == "LICENCE"
    assert body["credits_acquired"] == pytest.approx(53.0)
    assert body["ects_validation"]["is_valid"] is True
    assert len(body["semester_averages"]) == 2

    # Confirm multimodal image_url AND university-specific prompt were dispatched to VLM
    sent_json = m_post.call_args.kwargs["json"]
    user_parts = sent_json["messages"][1]["content"]
    assert any(p.get("type") == "image_url" for p in user_parts)
    text_part = next(p["text"] for p in user_parts if p.get("type") == "text")
    assert "ECTS" in text_part


def test_university_low_confidence_and_ects_error_trigger_hitl_review(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Low university metadata confidence (<0.85) or invalid ECTS (>180) trigger HITL review."""
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "test-vlm-key")

    noisy_univ = {
        "document_type": "RELEVE_UNIVERSITAIRE",
        "diploma_stage": "L2",
        "program_title": "Licence Informatique",
        "session_year": "2024-2025",
        "general_average": 13.50,
        "credits_acquired": 220,  # invalid > 180 ECTS!
        "credits_total": 60,
        "subjects": [
            {
                "name": "Algorithmique",
                "grade": 13.5,
                "coefficient": 3.0,
                "credits_acquired": 6,
                "confidence": 0.92,
            }
        ],
        "field_confidences": {
            "diploma_stage": 0.70,
            "program_title": 0.65,
            "session_year": 0.96,
            "general_average": 0.94,
            "credits_acquired": 0.60,
        },
    }
    with patch(
        "httpx.AsyncClient.post",
        new=AsyncMock(return_value=_mock_vlm_response(noisy_univ)),
    ):
        resp = client.post(
            "/api/v1/documents/extract-university-transcript",
            headers=_student_headers(),
            files={
                "file": (
                    REAL_LICENCE_ISIMS_PDF.name,
                    REAL_LICENCE_ISIMS_PDF.read_bytes(),
                    "application/pdf",
                )
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["needs_manual_review"] is True
    assert body["verification_status"] == "MISMATCH_RH"
    assert body["credits_acquired"] is None
    assert body["ects_validation"]["is_valid"] is False
    assert body["ects_validation"]["discrepancy_detected"] is True
    assert "diploma_stage" in body["low_confidence_fields"]
    assert "program_title" in body["low_confidence_fields"]
    assert "credits_acquired" in body["low_confidence_fields"]


def test_new_university_endpoints_enforce_rbac_and_sync_to_profile(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify RBAC (401/403) on new endpoints and Bonus-2 profile sync for L3 university PDF."""
    pdf_bytes = build_offline_isims_l3_digital_pdf()

    for path in (
        "/api/v1/documents/extract-university-transcript",
        "/api/v1/documents/extract-transcript",
    ):
        assert (
            client.post(path, files={"file": ("l3.pdf", pdf_bytes, "application/pdf")}).status_code
            == 401
        )
        dir_jwt = create_access_token(account_id="acc-dir-02", role="direction")
        assert (
            client.post(
                path,
                headers={"Authorization": f"Bearer {dir_jwt}"},
                files={"file": ("l3.pdf", pdf_bytes, "application/pdf")},
            ).status_code
            == 403
        )

    # One-shot extract-and-sync-transcript with university digital PDF -> PostgreSQL profile
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "VLM_FALLBACK_TO_LOCAL_PARSER", True)

    fake_db = FakeTranscriptProfileAsyncSession()
    acc_id, cand_id = _seed_candidate(fake_db)
    stu_token = create_access_token(
        account_id=str(acc_id),
        role="student",
        candidate_id=str(cand_id),
    )

    async def _override_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_db
    try:
        r_sync = client.post(
            "/api/v1/documents/extract-and-sync-transcript",
            headers={"Authorization": f"Bearer {stu_token}"},
            files={"file": ("isims_l3.pdf", pdf_bytes, "application/pdf")},
            data={"transcript_type": "university", "confirmed_by_student": "true"},
        )
        assert r_sync.status_code == 200, r_sync.text
        body = r_sync.json()
        assert body["document_type"] == "RELEVE_UNIVERSITAIRE"
        assert body["diploma_stage"] == "L3"
        assert body["verification_status"] == "CONFIRMED_BY_STUDENT"
        assert body["grades_persisted_count"] == 6
        profile = fake_db.profiles[cand_id]
        tx_facts = profile.facts["transcript_extraction"]
        assert tx_facts["diploma_category"] == "LICENCE"
        assert tx_facts["credits_acquired"] == pytest.approx(53.0)
        assert tx_facts["ects_validation"]["is_valid"] is True
        assert len(tx_facts["semester_averages"]) == 2
        assert tx_facts["pii_redacted"] is True
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 5. Field-Level Accuracy Evaluation Tests (Bac & L3 Gold Fixtures)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_field_level_accuracy_evaluator_on_bac_and_isims_l3_fixtures(
    monkeypatch: pytest.MonkeyPatch,
):
    """Evaluate 100% field-level accuracy, 0.0 MAE & 0% PII leak on Bac & L3 ISIMS fixtures."""
    from app.services.vlm_transcript_service import extract_transcript

    # A. Offline ISIMS L3 digital replica -> 100% field accuracy, 100% subject recall, 0.0 MAE
    monkeypatch.setattr(settings, "VLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "VLM_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_API_KEY", "")
    monkeypatch.setattr(settings, "VLM_FALLBACK_TO_LOCAL_PARSER", True)

    res_l3 = await extract_transcript(
        build_offline_isims_l3_digital_pdf(),
        file_name="isims_l3_eval.pdf",
        declared_content_type="application/pdf",
        transcript_hint="university",
    )
    report_l3 = evaluate_extraction_against_gold(res_l3, GOLD_LICENCE_L3_ISIMS_SFAX_2024)
    assert report_l3.field_accuracy == 1.0, report_l3.mismatches
    assert report_l3.subject_recall == 1.0, report_l3.mismatches
    assert report_l3.subject_grade_mae == pytest.approx(0.0)
    assert report_l3.ects_exact_match is True
    assert report_l3.pii_leak_detected is False
    assert report_l3.mismatches == []

    # B. Real anonymized Bac PDF with mocked VLM -> 100% field accuracy, 0.0 MAE, 0% PII leak
    monkeypatch.setattr(settings, "VLM_API_KEY", "test-vlm-key")
    bac_payload = {
        "document_type": "RELEVE_BAC",
        "diploma_stage": "BAC",
        "bac_section": "الرياضيات",
        "session_year": "2021",
        "session_type": "Principale",
        "student_name": None,
        "governorate": "صفاقس",
        "general_average": "11,51",
        "mention": "متوسط",
        "jury_decision": "Admis",
        "subjects": [
            {"name": "رياضيات", "grade": "09,25", "confidence": 0.97},
            {"name": "علوم فيزيائية", "grade": "11,50", "confidence": 0.96},
            {"name": "علوم الحياة والأرض", "grade": "12,50", "confidence": 0.96},
            {"name": "انقليزية", "grade": "13,50", "confidence": 0.97},
            {"name": "فرنسية", "grade": "08,50", "confidence": 0.96},
            {"name": "عربية", "grade": "10,75", "confidence": 0.96},
            {"name": "فلسفة", "grade": "07,50", "confidence": 0.95},
            {"name": "إعلامية", "grade": "17,00", "confidence": 0.98},
            {"name": "تربية بدنية", "grade": "18,66", "confidence": 0.97},
            {"name": "إسبانية", "grade": "11,25", "confidence": 0.95},
        ],
        "field_confidences": {
            "bac_section": 0.99,
            "session_year": 0.99,
            "general_average": 0.98,
        },
    }
    with patch(
        "httpx.AsyncClient.post",
        new=AsyncMock(return_value=_mock_vlm_response(bac_payload)),
    ):
        res_bac = await extract_transcript(
            REAL_BAC_PDF.read_bytes(),
            file_name=REAL_BAC_PDF.name,
            declared_content_type="application/pdf",
            transcript_hint="bac",
        )
    report_bac = evaluate_extraction_against_gold(res_bac, GOLD_BAC_SFAX_2021)
    assert report_bac.field_accuracy == 1.0, report_bac.mismatches
    assert report_bac.subject_recall == 1.0, report_bac.mismatches
    assert report_bac.subject_grade_mae == pytest.approx(0.0)
    assert report_bac.pii_leak_detected is False

    # C. Negative evaluator check: wrong average + leaked student_name must be caught
    tampered = res_l3.model_copy(
        update={"general_average": 18.0, "student_name": "Leaked Name", "pii_redacted": False}
    )
    report_bad = evaluate_extraction_against_gold(tampered, GOLD_LICENCE_L3_ISIMS_SFAX_2024)
    assert report_bad.field_accuracy < 1.0
    assert report_bad.pii_leak_detected is True
    assert any("general_average" in m for m in report_bad.mismatches)
    assert any("inpdp_pii_leak" in m for m in report_bad.mismatches)


def test_semester_credits_overflow_does_not_raise_validation_error() -> None:
    """Derived per-semester UE credits > 60 must degrade to None/MISMATCH_RH, never HTTP 500."""
    from app.services.vlm_transcript_service import _assemble_validated_result

    raw = {
        "document_type": "RELEVE_UNIVERSITAIRE",
        "diploma_stage": "L2",
        "program_title": "Licence Informatique",
        "session_year": "2024-2025",
        "general_average": 14.0,
        "credits_acquired": 60,
        "credits_total": 60,
        "subjects": [
            {
                "name": "UE1 — Algorithmique",
                "semester": "S3",
                "grade": 14.0,
                "coefficient": 3.0,
                "credits_acquired": 35.0,
                "credits_possible": 35.0,
                "confidence": 0.95,
            },
            {
                "name": "UE2 — Systèmes",
                "semester": "S3",
                "grade": 14.0,
                "coefficient": 3.0,
                "credits_acquired": 35.0,  # sum = 70 > 60
                "credits_possible": 35.0,
                "confidence": 0.95,
            },
        ],
        "field_confidences": {
            "diploma_stage": 0.95,
            "program_title": 0.95,
            "session_year": 0.95,
            "general_average": 0.95,
            "credits_acquired": 0.95,
        },
    }
    res = _assemble_validated_result(
        raw,
        file_name="univ.pdf",
        content_type="application/pdf",
        file_size_bytes=1234,
        extraction_source="vlm_live",
        model_used="test",
        latency_ms=1,
    )
    assert len(res.semester_averages) == 1
    assert res.semester_averages[0].credits_acquired is None
    assert res.semester_averages[0].credits_possible is None


def test_university_option_ue_uses_standard_weighted_average() -> None:
    """University 'UE Optionnelle' must count with full grade*coeff, not Bac >10 bonus."""
    from app.services.vlm_transcript_service import _assemble_validated_result

    raw = {
        "document_type": "RELEVE_UNIVERSITAIRE",
        "diploma_stage": "L3",
        "program_title": "Licence Informatique",
        "session_year": "2024-2025",
        "general_average": 14.0,  # (16*2 + 12*2) / 4 = 14.0
        "credits_acquired": 60,
        "credits_total": 60,
        "subjects": [
            {
                "name": "UE Fondamentale — IA",
                "semester": "S5",
                "grade": 16.0,
                "coefficient": 2.0,
                "confidence": 0.98,
            },
            {
                "name": "UE Optionnelle — Cloud Computing",
                "semester": "S5",
                "grade": 12.0,
                "coefficient": 2.0,
                "is_optional": True,
                "confidence": 0.98,
            },
        ],
        "field_confidences": {
            "diploma_stage": 0.98,
            "program_title": 0.98,
            "session_year": 0.98,
            "general_average": 0.98,
            "credits_acquired": 0.98,
        },
    }
    res = _assemble_validated_result(
        raw,
        file_name="univ.pdf",
        content_type="application/pdf",
        file_size_bytes=1234,
        extraction_source="vlm_live",
        model_used="test",
        latency_ms=1,
    )
    assert res.calculated_average == pytest.approx(14.0)
    assert res.discrepancy_detected is False
    assert all(s.is_optional is False for s in res.subjects)


def test_normalize_diploma_stage_l1_dut() -> None:
    """L1 DUT context returns ('L1', 'DUT') rather than ('L1', 'LICENCE')."""
    from app.services.vlm_transcript_service import normalize_diploma_stage

    stage, cat = normalize_diploma_stage("Première année", program_title="DUT Informatique")
    assert (stage, cat) == ("L1", "DUT")
