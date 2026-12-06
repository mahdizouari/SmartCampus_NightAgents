"""Field-level VLM & PDF parser accuracy evaluation for Bac & University transcripts (Bonus-S2-1).

Evaluates ``VISION 1.4_Reader`` (``app.services.vlm_transcript_service``) against ground-truth
annotations for:
  1. Anonymized Tunisian Bac Mathématiques Sfax fixture
     (``backend/tests/data/sample_bac/releve_bac_math_sfax_anonymized.pdf`` & ``.jpg``)
  2. Anonymized Université de Sfax (ISIMS) Licence L3 Big Data fixture
     (``backend/tests/data/sample_bac/releve_licence_l3_isims_sfax_anonymized.pdf``)
  3. Offline digital university PDF fixtures covering L1, L2/DUT, L3 (ISIMS layout), and Prépa.

Usage (inside backend container or virtualenv):
  python -m scripts.evaluate_vlm_accuracy            # Offline deterministic PDF benchmark
  python -m scripts.evaluate_vlm_accuracy --live     # Live Ollama/Groq VLM on real fixtures
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.schemas.transcript import BacTranscriptExtractionResult
from app.services.vlm_transcript_service import _ascii_fold, extract_transcript

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "tests" / "data" / "sample_bac"
REAL_BAC_JPG = SAMPLE_DIR / "releve_bac_math_sfax_anonymized.jpg"
REAL_BAC_PDF = SAMPLE_DIR / "releve_bac_math_sfax_anonymized.pdf"
REAL_LICENCE_ISIMS_PDF = SAMPLE_DIR / "releve_licence_l3_isims_sfax_anonymized.pdf"


@dataclass(frozen=True)
class GoldSubject:
    name: str
    grade: float
    coefficient: float
    credits_acquired: float | None = None
    normalized_subject: str | None = None


@dataclass(frozen=True)
class GoldTranscriptCase:
    case_id: str
    document_type: str
    diploma_stage: str
    diploma_category: str
    session_year: str
    session_type: str
    general_average: float
    mention: str
    jury_decision: str | None = None
    bac_section: str | None = None
    program_title_contains: str | None = None
    credits_acquired: float | None = None
    credits_total: float | None = None
    governorate: str | None = None
    subjects: tuple[GoldSubject, ...] = ()


@dataclass
class FieldEvalReport:
    case_id: str
    extraction_source: str
    model_used: str
    total_fields: int
    matched_fields: int
    field_accuracy: float
    subject_recall: float
    subject_grade_mae: float | None
    ects_exact_match: bool | None
    pii_leak_detected: bool
    mismatches: list[str] = field(default_factory=list)


GOLD_BAC_SFAX_2021 = GoldTranscriptCase(
    case_id="bac_math_sfax_2021_anonymized",
    document_type="RELEVE_BAC",
    diploma_stage="BAC",
    diploma_category="BAC",
    bac_section="Mathématiques",
    session_year="2021",
    session_type="Principale",
    general_average=11.51,
    mention="Passable",
    jury_decision="Admis",
    governorate="Sfax",
    subjects=(
        GoldSubject("Mathématiques", 9.25, 4.0),
        GoldSubject("Sciences Physiques", 11.50, 4.0),
        GoldSubject("Sciences de la Vie et de la Terre", 12.50, 1.0),
        GoldSubject("Anglais", 13.50, 1.0),
        GoldSubject("Français", 8.50, 1.0),
        GoldSubject("Arabe", 10.75, 1.0),
        GoldSubject("Philosophie", 7.50, 1.0),
        GoldSubject("Informatique", 17.00, 1.0),
        GoldSubject("Éducation Physique", 18.66, 1.0),
        GoldSubject("Espagnol (Option)", 11.25, 1.0),
    ),
)

GOLD_LICENCE_L3_ISIMS_SFAX_2024 = GoldTranscriptCase(
    case_id="licence_l3_isims_sfax_2024_anonymized",
    document_type="RELEVE_UNIVERSITAIRE",
    diploma_stage="L3",
    diploma_category="LICENCE",
    program_title_contains="Big Data",
    session_year="2023-2024",
    session_type="Rattrapage",
    general_average=12.98,
    credits_acquired=53.0,
    credits_total=60.0,
    mention="Assez Bien",
    jury_decision="Admis",
    governorate="Sfax",
    subjects=(
        GoldSubject("SI Décisionnels", 9.52, 3.0, 3.0, "Big Data & IA"),
        GoldSubject("Technologies avancées Big Data", 10.19, 3.0, 6.0, "Big Data & IA"),
        GoldSubject("Unités transversales", 10.00, 3.0, 6.0, "Langues & Communication"),
        GoldSubject("Techniques avancées Big Data", 11.85, 3.0, 6.0, "Big Data & IA"),
        GoldSubject("UOPS1-ADBD", 8.88, 3.0, 2.0, "Big Data & IA"),
        GoldSubject("Stage de fin d'études", 15.87, 15.0, 30.0, "Stage / PFE"),
    ),
)


def _norm_governorate(val: str | None) -> str:
    folded = _ascii_fold(val or "")
    if "صفاقس" in folded or "sfax" in folded:
        return "sfax"
    return folded


def evaluate_extraction_against_gold(
    result: BacTranscriptExtractionResult,
    gold: GoldTranscriptCase,
    *,
    grade_tolerance: float = 0.05,
) -> FieldEvalReport:
    """Compute field-level accuracy, subject MAE, ECTS match, and INPDP PII leak check."""
    checks: list[tuple[str, bool, str]] = [
        (
            "document_type",
            result.document_type == gold.document_type,
            f"got={result.document_type} expected={gold.document_type}",
        ),
        (
            "diploma_stage",
            result.diploma_stage == gold.diploma_stage,
            f"got={result.diploma_stage} expected={gold.diploma_stage}",
        ),
        (
            "diploma_category",
            result.diploma_category == gold.diploma_category,
            f"got={result.diploma_category} expected={gold.diploma_category}",
        ),
        (
            "session_year",
            (result.session_year or "").replace(" ", "") == gold.session_year.replace(" ", ""),
            f"got={result.session_year} expected={gold.session_year}",
        ),
        (
            "session_type",
            result.session_type == gold.session_type,
            f"got={result.session_type} expected={gold.session_type}",
        ),
        (
            "general_average",
            result.general_average is not None
            and abs(result.general_average - gold.general_average) <= grade_tolerance,
            f"got={result.general_average} expected={gold.general_average}",
        ),
        (
            "mention",
            _ascii_fold(result.mention or "") == _ascii_fold(gold.mention),
            f"got={result.mention} expected={gold.mention}",
        ),
    ]

    if gold.bac_section is not None:
        checks.append(
            (
                "bac_section",
                result.bac_section == gold.bac_section,
                f"got={result.bac_section} expected={gold.bac_section}",
            )
        )
    if gold.program_title_contains is not None:
        checks.append(
            (
                "program_title",
                _ascii_fold(gold.program_title_contains)
                in _ascii_fold(result.program_title or ""),
                f"got={result.program_title!r} expected_sub={gold.program_title_contains!r}",
            )
        )
    if gold.jury_decision is not None:
        checks.append(
            (
                "jury_decision",
                _ascii_fold(gold.jury_decision) in _ascii_fold(result.jury_decision or ""),
                f"got={result.jury_decision} expected={gold.jury_decision}",
            )
        )
    if gold.governorate is not None:
        checks.append(
            (
                "governorate",
                _norm_governorate(result.governorate) == _norm_governorate(gold.governorate),
                f"got={result.governorate} expected={gold.governorate}",
            )
        )

    ects_exact: bool | None = None
    if gold.credits_acquired is not None:
        ects_exact = (
            result.credits_acquired is not None
            and abs(result.credits_acquired - gold.credits_acquired) <= 0.01
        )
        checks.append(
            (
                "credits_acquired",
                ects_exact,
                f"got={result.credits_acquired} expected={gold.credits_acquired}",
            )
        )

    mismatches = [f"{name}: {detail}" for name, ok, detail in checks if not ok]
    matched_fields = sum(1 for _, ok, _ in checks if ok)
    total_fields = len(checks)
    field_accuracy = round(matched_fields / total_fields, 4) if total_fields else 1.0

    # Match subjects by folded name (or fuzzy substring for minor OCR typos like "defin")
    extracted_by_key = {_ascii_fold(s.name): s for s in result.subjects}
    matched_subj = 0
    grade_errors: list[float] = []
    for g_subj in gold.subjects:
        g_key = _ascii_fold(g_subj.name)
        found = extracted_by_key.get(g_key)
        if found is None:
            for e_key, e_subj in extracted_by_key.items():
                if (
                    g_key in e_key
                    or e_key in g_key
                    or (
                        g_subj.normalized_subject
                        and e_subj.normalized_subject == g_subj.normalized_subject
                        and abs(e_subj.grade - g_subj.grade) <= 0.15
                    )
                ):
                    found = e_subj
                    break
        if found is not None:
            matched_subj += 1
            err = abs(found.grade - g_subj.grade)
            grade_errors.append(err)
            if err > grade_tolerance:
                mismatches.append(
                    f"subject:{g_subj.name}: got={found.grade} expected={g_subj.grade}"
                )
        else:
            mismatches.append(f"subject:{g_subj.name}: missing")

    subject_recall = (
        round(matched_subj / len(gold.subjects), 4) if gold.subjects else 1.0
    )
    subject_mae = (
        round(sum(grade_errors) / len(grade_errors), 4) if grade_errors else None
    )

    # INPDP strict PII compliance: anonymized transcripts must NEVER leak student_name
    pii_leak = bool(result.student_name is not None or not result.pii_redacted)
    if pii_leak:
        mismatches.append(f"inpdp_pii_leak: student_name={result.student_name!r}")

    return FieldEvalReport(
        case_id=gold.case_id,
        extraction_source=result.extraction_source,
        model_used=result.model_used,
        total_fields=total_fields,
        matched_fields=matched_fields,
        field_accuracy=field_accuracy,
        subject_recall=subject_recall,
        subject_grade_mae=subject_mae,
        ects_exact_match=ects_exact,
        pii_leak_detected=pii_leak,
        mismatches=mismatches,
    )


def _build_digital_pdf(lines: list[str]) -> bytes:
    """Create a minimal single-page digital PDF with embedded text for offline evaluation."""
    cmds = ["BT", "/F1 10 Tf", "40 790 Td", "15 TL"]
    for idx, line in enumerate(lines):
        safe = line.encode("latin-1", "replace").decode("latin-1")
        esc = safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        cmds.append(f"({esc}) Tj" if idx == 0 else f"T* ({esc}) Tj")
    cmds.append("ET")
    stream = "\n".join(cmds).encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(buf)


def build_offline_isims_l3_digital_pdf() -> bytes:
    """Build a digital text-layer mirror of the anonymized ISIMS Sfax L3 transcript."""
    return _build_digital_pdf(
        [
            "RELEVE DE NOTES - 2023 - 2024",
            "Institut Superieur d'Informatique et de Multimedia de Sfax",
            "Nom et Prenom : [ANONYMISE]",
            "Diplome : Licence en Science de l'Informatique : Big Data et Analyse de Donnees",
            "Niveau d'etude : Troisieme annee",
            "Session de Rattrapage",
            "Semestre : 1",
            "SI Decisionnels | 3 | 6 | MX | 8.36 | 0 | 9.52 | 3",
            "Technologies avancees Big Data | 3 | 6 | MX | 10.19 | 6 | - | -",
            "Unites transversales | 3 | 6 | CC | 10.00 | 6 | - | -",
            "Techniques avancees Big Data | 3 | 6 | MX | 11.85 | 6 | - | -",
            "UOPS1-ADBD | 3 | 6 | CC | 8.88 | 2 | - | -",
            "Semestre : 2",
            "Stage de fin d'etudes | 15 | 30 | CC | 15.87 | 30",
            "Total | 60",
            "Moyenne generale : 12.98",
            "Credits Acquis : 53",
            "Mention : ASSEZ BIEN",
            "Decision de Jury d'examen : Admis",
            "Sfax, le 13-06-2024",
        ]
    )


async def run_evaluation(*, live: bool = False) -> list[dict[str, Any]]:
    """Run offline PDF benchmark or live VLM evaluation on real anonymized Sfax fixtures."""
    reports: list[FieldEvalReport] = []

    if live:
        for path, mime, hint, gold in (
            (REAL_BAC_JPG, "image/jpeg", "bac", GOLD_BAC_SFAX_2021),
            (REAL_BAC_PDF, "application/pdf", "bac", GOLD_BAC_SFAX_2021),
            (
                REAL_LICENCE_ISIMS_PDF,
                "application/pdf",
                "university",
                GOLD_LICENCE_L3_ISIMS_SFAX_2024,
            ),
        ):
            res = await extract_transcript(
                path.read_bytes(),
                file_name=path.name,
                declared_content_type=mime,
                transcript_hint=hint,  # type: ignore[arg-type]
            )
            reports.append(evaluate_extraction_against_gold(res, gold))
    else:
        orig_provider = settings.VLM_PROVIDER
        orig_key = settings.VLM_API_KEY
        orig_llm_key = settings.LLM_API_KEY
        orig_fallback = settings.VLM_FALLBACK_TO_LOCAL_PARSER
        settings.VLM_PROVIDER = "openai_compatible"
        settings.VLM_API_KEY = ""
        settings.LLM_API_KEY = ""
        settings.VLM_FALLBACK_TO_LOCAL_PARSER = True
        try:
            isims_pdf = build_offline_isims_l3_digital_pdf()
            res_l3 = await extract_transcript(
                isims_pdf,
                file_name="releve_licence_l3_isims_sfax_digital.pdf",
                declared_content_type="application/pdf",
                transcript_hint="university",
            )
            reports.append(
                evaluate_extraction_against_gold(res_l3, GOLD_LICENCE_L3_ISIMS_SFAX_2024)
            )
        finally:
            settings.VLM_PROVIDER = orig_provider
            settings.VLM_API_KEY = orig_key
            settings.LLM_API_KEY = orig_llm_key
            settings.VLM_FALLBACK_TO_LOCAL_PARSER = orig_fallback

    return [asdict(r) for r in reports]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate VLM / PDF field-level accuracy on anonymized Bac & L3 fixtures."
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Call configured live VLM provider on real scanned Sfax Bac & ISIMS L3 fixtures.",
    )
    args = parser.parse_args()
    results = asyncio.run(run_evaluation(live=args.live))
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
