"""Unit & API tests for SA-79: 1.3_Gatekeeper & 1.5_Advisor (eligibility & compatibility)"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.deps import create_access_token
from app.core.rate_limit import clear_rate_limit_store_for_tests
from app.main import app
from app.models.catalog import Program, ProgramPrerequisite
from app.models.users import Candidate, CandidateProfile, DeclaredGrade
from app.schemas.eligibility import EligibilityEvaluationRequest, SubjectGradeInput
from app.services.eligibility_service import (
    WEIGHT_DOMAIN_INTERESTS,
    WEIGHT_ELIGIBILITY_ALIGNMENT,
    WEIGHT_GENERAL_AVERAGE,
    WEIGHT_SUBJECT_ALIGNMENT,
    _classify_specialty_family,
    _hydrate_from_candidate_db,
    evaluate_eligibility_and_compatibility,
    evaluate_program_eligibility,
    normalize_bac_section,
    normalize_subject_name,
    parse_allowed_bac_sections,
    score_compatibilite,
)

# ---------------------------------------------------------------------------
# In-Memory PostgreSQL Catalog Fixture Mirroring backend/scripts/seed_db.py
# ---------------------------------------------------------------------------


def _build_seeded_catalog() -> tuple[list[Program], list[ProgramPrerequisite]]:
    """Build Program & ProgramPrerequisite ORM objects matching backend/scripts/seed_db.py."""
    program_specs = [
        (
            "IIT-ING-GLID",
            "iit",
            "Cycle Ingénieur — Génie Logiciel et Informatique Décisionnelle (GLID)",
            "cycle_ingenieur",
            "Ingénieur en Génie Logiciel et Informatique Décisionnelle",
            3,
            "Développement logiciel, architectures cloud, web/mobile, bases de données et BI.",
            "https://iit.tn/filieres-ingenieur/genie-informatique/",
        ),
        (
            "IIT-ING-ARSI",
            "iit",
            "Cycle Ingénieur — Architecture des Réseaux et Systèmes Informatiques (ARSI)",
            "cycle_ingenieur",
            "Ingénieur en Réseaux et Systèmes Informatiques",
            3,
            "Réseaux, cybersécurité, systèmes distribués et infrastructures cloud.",
            "https://iit.tn/filieres-ingenieur/genie-informatique/",
        ),
        (
            "IIT-ING-DSIA",
            "iit",
            "Cycle Ingénieur — Data Science et Intelligence Artificielle (SDIA / DSIA)",
            "cycle_ingenieur",
            "Ingénieur en Data Science et Intelligence Artificielle",
            3,
            "Machine learning, deep learning, IA générative, data science et big data.",
            "https://iit.tn/filieres-ingenieur/genie-informatique/",
        ),
        (
            "IIT-ING-MECA",
            "iit",
            "Cycle Ingénieur — Génie Mécanique",
            "cycle_ingenieur",
            "Ingénieur en Génie Mécanique",
            3,
            "Conception mécanique CAO, mécatronique, robotique industrielle.",
            "https://iit.tn/filieres-ingenieur/genie-mecanique-2/",
        ),
        (
            "IIT-ING-INDUS",
            "iit",
            "Cycle Ingénieur — Génie Industriel",
            "cycle_ingenieur",
            "Ingénieur en Génie Industriel & Supply Chain",
            3,
            "Optimisation des processus industriels, logistique, Supply Chain, lean.",
            "https://iit.tn/filieres-ingenieur/genie-industriel-2/",
        ),
        (
            "IIT-ING-ENER",
            "iit",
            "Cycle Ingénieur — Génie Énergétique & Environnement",
            "cycle_ingenieur",
            "Ingénieur en Génie Énergétique",
            3,
            "Efficacité énergétique, énergies renouvelables, solaire et thermique.",
            "TODO(corpus): official_iit_energy_url_pending",
        ),
        (
            "IIT-ING-CIVIL",
            "iit",
            "Cycle Ingénieur — Génie Civil",
            "cycle_ingenieur",
            "Ingénieur en Génie Civil & Bâtiment",
            3,
            "Structures béton armé, géotechnique, BTP, BIM et infrastructures.",
            "https://iit.tn/filieres-ingenieur/genie-civil/",
        ),
        (
            "IIT-PREPA",
            "iit",
            "Classes Préparatoires Intégrées",
            "prepa",
            "Cycle Préparatoire Scientifique et Technologique",
            2,
            "Mathématiques, physique, chimie, STA et informatique préparant au cycle ingénieur.",
            "https://iit.tn/prepa/",
        ),
        (
            "IIT-LIC-INFO",
            "iit",
            "Licence en Sciences de l'Informatique",
            "licence",
            "Licence en Sciences Informatiques",
            3,
            "Génie logiciel, systèmes intelligents, bases de données, réseaux, web/mobile et IA.",
            "https://iit.tn/genie-logiciel-systemes-intelligents/",
        ),
        (
            "ISB-LIC-BUSINESS",
            "isb",
            "Licence Administration des Affaires",
            "licence",
            "Bachelor en Administration des Affaires",
            3,
            "Management international, entrepreneuriat, stratégie commerciale et entreprise.",
            "TODO(corpus): ISB_catalogue_2026.pdf",
        ),
        (
            "ISB-LIC-FINANCE",
            "isb",
            "Licence Finance & Comptabilité",
            "licence",
            "Bachelor en Finance et Comptabilité",
            3,
            "Analyse financière, finance d'entreprise, comptabilité, fiscalité et audit.",
            "TODO(corpus): ISB_catalogue_2026.pdf",
        ),
        (
            "ISB-LIC-MARKETING",
            "isb",
            "Licence Marketing & Communication Digitale",
            "licence",
            "Bachelor en Marketing Digital",
            3,
            "Stratégie digitale, brand content, SEO/SEM, réseaux sociaux et commerce.",
            "TODO(corpus): ISB_catalogue_2026.pdf",
        ),
        (
            "ISB-MASTER-MGMT",
            "isb",
            "Master Management Stratégique & International",
            "master",
            "Master en Management Stratégique",
            2,
            "Direction d'entreprises, transformation numérique et management des organisations.",
            "TODO(corpus): ISB_catalogue_2026.pdf",
        ),
        (
            "ISA-ARCHI-1",
            "isa",
            "Diplôme du Premier Cycle d'Études en Architecture",
            "licence",
            "Diplôme du Premier Cycle en Architecture",
            3,
            "Projet architectural, théorie de l'espace, dessin technique et géométrie.",
            "TODO(corpus): ISA_catalogue_architecture_2026.pdf",
        ),
        (
            "ISA-ARCHI-2",
            "isa",
            "Deuxième Cycle — Diplôme National d'Architecte",
            "master",
            "Diplôme National d'Architecte (DNA)",
            2,
            "Urbanisme, conception bioclimatique, sauvegarde du patrimoine et architecture.",
            "TODO(corpus): ISA_catalogue_architecture_2026.pdf",
        ),
        (
            "ISA-LIC-DESIGN",
            "isa",
            "Licence en Architecture d'Intérieur & Design d'Espace",
            "licence",
            "Bachelor en Architecture d'Intérieur",
            3,
            "Aménagement d'espaces, design d'environnement, mobilier et rendu 3D.",
            "TODO(corpus): ISA_catalogue_design_2026.pdf",
        ),
    ]

    programs: list[Program] = []
    id_by_code: dict[str, uuid.UUID] = {}
    for code, school, title, deg_lvl, deg_title, duration, desc, src in program_specs:
        pid = uuid.uuid5(uuid.NAMESPACE_DNS, f"smartcampus.program.{code}")
        id_by_code[code] = pid
        programs.append(
            Program(
                id=pid,
                code=code,
                school_code=school,
                title=title,
                degree_level=deg_lvl,
                degree_title=deg_title,
                duration_years=duration,
                study_modes=["PRESENTIEL"],
                description=desc,
                is_active=True,
                source_document=src,
            )
        )

    prereq_specs = [
        ("IIT-ING-GLID", "bac", "Baccalauréat Mathématiques / Sciences / Info", 12.00),
        ("IIT-ING-GLID", "prepa", "Concours National aux Écoles d'Ingénieurs", 10.00),
        ("IIT-ING-GLID", "passerelle", "Licence Informatique ou équivalent (Bac+3)", 12.00),
        ("IIT-ING-ARSI", "bac", "Baccalauréat Mathématiques / Sciences / Technique", 11.50),
        ("IIT-ING-ARSI", "prepa", "Prépa Intégrée ou Concours National", 10.00),
        ("IIT-ING-DSIA", "bac", "Baccalauréat Mathématiques ou Sciences", 12.50),
        ("IIT-ING-DSIA", "prepa", "Concours National aux Écoles d'Ingénieurs", 10.00),
        ("IIT-ING-DSIA", "passerelle", "Licence Data / Info / Mathématiques appliquées", 12.50),
        ("IIT-ING-MECA", "bac", "Baccalauréat Technique, Maths ou Sciences", 11.50),
        ("IIT-ING-MECA", "prepa", "Prépa MP / PC / PT ou Concours National", 10.00),
        ("IIT-ING-INDUS", "bac", "Baccalauréat Scientifique ou Technique", 11.50),
        ("IIT-ING-INDUS", "prepa", "Prépa Scientifique ou Concours National", 10.00),
        ("IIT-ING-ENER", "bac", "Baccalauréat Sciences, Maths ou Technique", 11.50),
        ("IIT-ING-CIVIL", "bac", "Baccalauréat Sciences, Maths ou Technique", 12.00),
        ("IIT-ING-CIVIL", "prepa", "Prépa MP / PC / PT ou Concours National", 10.00),
        ("IIT-PREPA", "bac", "Baccalauréat Sciences, Maths ou Technique", 12.50),
        ("IIT-LIC-INFO", "bac", "Baccalauréat toutes filières scientifiques", 10.00),
        ("ISB-LIC-BUSINESS", "bac", "Baccalauréat Économie / Gestion ou Général", 11.00),
        ("ISB-LIC-FINANCE", "bac", "Baccalauréat Économie / Gestion ou Maths", 11.50),
        ("ISB-LIC-MARKETING", "bac", "Baccalauréat toutes filières", 10.00),
        ("ISB-MASTER-MGMT", "licence", "Licence en Sciences de Gestion / Économie", 12.50),
        ("ISB-MASTER-MGMT", "passerelle", "Diplôme Bac+3 équivalent avec entretien", 12.00),
        ("ISA-ARCHI-1", "bac", "Baccalauréat Sciences, Maths ou Technique", 11.50),
        ("ISA-ARCHI-2", "passerelle", "Diplôme 1er Cycle Architecture (Bac+3)", 12.00),
        ("ISA-LIC-DESIGN", "bac", "Baccalauréat toutes filières + entretien artistique", 10.00),
    ]

    prereqs: list[ProgramPrerequisite] = []
    for idx, (code, track, diploma, min_avg) in enumerate(prereq_specs, start=1):
        source = (
            "https://iit.tn/test/procedure-et-frais-dinscription/"
            if code.startswith("IIT-")
            else "TODO(corpus): grille_admission_NAU_2026.pdf"
        )
        prereqs.append(
            ProgramPrerequisite(
                id=uuid.uuid5(uuid.NAMESPACE_DNS, f"smartcampus.prereq.{code}.{track}.{idx}"),
                program_id=id_by_code[code],
                entry_track=track,
                required_diploma=diploma,
                min_average=Decimal(f"{min_avg:.2f}"),
                notes="",
                source_document=source,
            )
        )

    return programs, prereqs


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class InMemoryEligibilitySession:
    """Minimal async DB session serving seeded Program, Prerequisite & Candidate ORM rows."""

    def __init__(
        self,
        *,
        programs: list[Program] | None = None,
        prereqs: list[ProgramPrerequisite] | None = None,
        candidates: list[Candidate] | None = None,
        profiles: list[CandidateProfile] | None = None,
        grades: list[DeclaredGrade] | None = None,
    ) -> None:
        if programs is None or prereqs is None:
            seeded_progs, seeded_prereqs = _build_seeded_catalog()
            self.programs = programs if programs is not None else seeded_progs
            self.prereqs = prereqs if prereqs is not None else seeded_prereqs
        else:
            self.programs = programs
            self.prereqs = prereqs
        self.candidates = candidates or []
        self.profiles = profiles or []
        self.grades = grades or []

    async def execute(self, stmt: Any) -> _FakeResult:
        entity = stmt.column_descriptions[0]["entity"]
        compiled = stmt.compile()
        params = dict(compiled.params)

        if entity is Program:
            rows = [p for p in self.programs if p.is_active]
            for key, val in params.items():
                if "school_code" in key and isinstance(val, str):
                    rows = [p for p in rows if p.school_code == val]
                elif "code" in key and isinstance(val, (list, tuple, set)):
                    allowed = set(val)
                    rows = [p for p in rows if p.code in allowed]
            rows.sort(key=lambda p: (p.school_code, p.code))
            return _FakeResult(rows)

        if entity is ProgramPrerequisite:
            rows = list(self.prereqs)
            for key, val in params.items():
                if "program_id" in key and isinstance(val, (list, tuple, set)):
                    allowed_ids = set(val)
                    rows = [pr for pr in rows if pr.program_id in allowed_ids]
            return _FakeResult(rows)

        if entity is CandidateProfile:
            target_id = next(iter(params.values()), None)
            rows = [cp for cp in self.profiles if cp.candidate_id == target_id]
            return _FakeResult(rows)

        if entity is DeclaredGrade:
            target_id = next(iter(params.values()), None)
            rows = [gr for gr in self.grades if gr.candidate_id == target_id]
            return _FakeResult(rows)

        if entity is Candidate:
            target_id = next(iter(params.values()), None)
            rows = [c for c in self.candidates if c.id == target_id]
            return _FakeResult(rows)

        raise AssertionError(f"Unexpected SQLAlchemy entity queried: {entity}")


@pytest.mark.asyncio
async def test_hydrate_candidate_profile_uses_dossier_subject_grades():
    candidate_id = uuid.uuid4()
    profile = CandidateProfile(
        candidate_id=candidate_id,
        facts={
            "subject_grades": [
                {
                    "subject_name": "Mathématiques",
                    "grade": 17.5,
                    "grade_scale": 20.0,
                    "coefficient": 4.0,
                }
            ]
        },
        current_education_level="BAC",
        declared_overall_avg=Decimal("15.25"),
    )
    db = InMemoryEligibilitySession(profiles=[profile], grades=[])

    hydrated = await _hydrate_from_candidate_db(
        db,
        candidate_id,
        EligibilityEvaluationRequest(candidate_id=candidate_id),
    )

    assert hydrated[0] == "BAC"
    assert hydrated[3] == 15.25
    assert len(hydrated[4]) == 1
    assert hydrated[4][0].subject_name == "Mathématiques"
    assert hydrated[4][0].grade == 17.5
    assert hydrated[4][0].coefficient == 4.0
    assert hydrated[4][0].entry_source == "DECLARED_CHAT"


@pytest.mark.asyncio
async def test_hydrate_candidate_profile_skips_malformed_dossier_grades():
    candidate_id = uuid.uuid4()
    profile = CandidateProfile(
        candidate_id=candidate_id,
        facts={
            "subject_grades": [
                {"subject_name": "Mathématiques", "grade": 16.0, "grade_scale": 20.0},
                {"subject_name": "", "grade": -5.0},
            ]
        },
        current_education_level="BAC",
    )
    db = InMemoryEligibilitySession(profiles=[profile], grades=[])

    hydrated = await _hydrate_from_candidate_db(
        db,
        candidate_id,
        EligibilityEvaluationRequest(candidate_id=candidate_id),
    )

    assert len(hydrated[4]) == 1
    assert hydrated[4][0].subject_name == "Mathématiques"


@pytest.fixture(autouse=True)
def _reset_local_rate_limits():
    clear_rate_limit_store_for_tests()
    yield
    clear_rate_limit_store_for_tests()


# ---------------------------------------------------------------------------
# 1. Pure Normalization & Catalog Rule Parsing Tests
# ---------------------------------------------------------------------------


def test_normalize_bac_section_variants() -> None:
    assert normalize_bac_section("Bac Mathématiques") == "MATH"
    assert normalize_bac_section("Maths") == "MATH"
    assert normalize_bac_section("Bac Sciences Expérimentales") == "SCIENCES_EXP"
    assert normalize_bac_section("Bac Informatique") == "INFORMATIQUE"
    assert normalize_bac_section("Bac Technique") == "TECHNIQUE"
    assert normalize_bac_section("Bac Économie & Gestion") == "ECONOMIE_GESTION"
    assert normalize_bac_section("Bac Lettres") == "LETTRES"
    assert normalize_bac_section("Bac Sport") == "SPORT"
    assert normalize_bac_section("") is None


def test_normalize_subject_name_prevents_substring_false_matches() -> None:
    assert normalize_subject_name("Mathématiques") == "MATH"
    assert normalize_subject_name("Physique-Chimie") == "PHYSICS"
    assert normalize_subject_name("Algorithmes et Programmation") == "CS"
    assert normalize_subject_name("STI") == "CS"
    assert normalize_subject_name("Intelligence Artificielle") == "CS"
    assert normalize_subject_name("IA") == "CS"
    # Regression checks: "gestion" contains "sti", "analyse financière" contains "ia"/"analyse"
    assert normalize_subject_name("Gestion") == "MANAGEMENT"
    assert normalize_subject_name("Comptabilité") == "MANAGEMENT"
    assert normalize_subject_name("Analyse financière") == "MANAGEMENT"
    assert normalize_subject_name("Économie") == "ECONOMICS"
    assert normalize_subject_name("Dessin Technique") == "TECH"
    assert normalize_subject_name("Dessin Architectural") == "ARTS"


def test_normalize_bac_section_arabic_derja_and_arabizi() -> None:
    assert normalize_bac_section("باك رياضيات") == "MATH"
    assert normalize_bac_section("بكالوريا علوم تجريبية") == "SCIENCES_EXP"
    assert normalize_bac_section("باك إعلامية") == "INFORMATIQUE"
    assert normalize_bac_section("باك اقتصاد وتصرف") == "ECONOMIE_GESTION"
    assert normalize_bac_section("باك تقنية") == "TECHNIQUE"
    assert normalize_bac_section("باك آداب") == "LETTRES"
    assert normalize_bac_section("باك رياضة") == "SPORT"
    assert normalize_bac_section("bac 3loum") == "SCIENCES_EXP"
    assert normalize_bac_section("bac e3lamiya") == "INFORMATIQUE"
    assert normalize_bac_section("bac i9tisad") == "ECONOMIE_GESTION"
    assert normalize_bac_section("bac riyadhiyet") == "MATH"


def test_normalize_subject_name_arabic_derja_and_arabizi() -> None:
    assert normalize_subject_name("رياضيات") == "MATH"
    assert normalize_subject_name("الرياضيات") == "MATH"
    assert normalize_subject_name("فيزياء") == "PHYSICS"
    assert normalize_subject_name("إعلامية") == "CS"
    assert normalize_subject_name("برمجة") == "CS"
    assert normalize_subject_name("ذكاء اصطناعي") == "CS"
    assert normalize_subject_name("اقتصاد") == "ECONOMICS"
    assert normalize_subject_name("تصرف") == "MANAGEMENT"
    assert normalize_subject_name("تحليل مالي") == "MANAGEMENT"
    assert normalize_subject_name("هندسة معمارية") == "ARTS"
    assert normalize_subject_name("barmaja") == "CS"
    assert normalize_subject_name("maliya") == "MANAGEMENT"
    assert normalize_subject_name("i9tisad") == "ECONOMICS"


@pytest.mark.asyncio
async def test_arabic_derja_and_arabizi_full_evaluation_preserves_unicode() -> None:
    db = InMemoryEligibilitySession()

    # 1. Arabic-script profile with definite-article and indefinite interests
    ar_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="باك",
            bac_section="باك رياضيات",
            general_average=15.5,
            subjects=[
                SubjectGradeInput(subject_name="رياضيات", grade=17.5, coefficient=4),
                SubjectGradeInput(subject_name="إعلامية", grade=18.0, coefficient=2),
            ],
            interests=["الذكاء الاصطناعي", "برمجة"],
            top_n=3,
        ),
    )
    assert ar_resp.overall_status == "ELIGIBLE"
    assert ar_resp.normalized_bac_section == "MATH"
    assert ar_resp.normalized_entry_track == "bac"
    top_codes = [r.program_code for r in ar_resp.recommendations]
    assert "IIT-ING-DSIA" in top_codes
    assert "IIT-ING-GLID" in top_codes
    dsia_rec = next(r for r in ar_resp.recommendations if r.program_code == "IIT-ING-DSIA")
    interest_crit = next(c for c in dsia_rec.score_breakdown if c.criterion == "domain_interests")
    assert interest_crit.raw_score >= 60.0
    assert {m.normalized_subject for m in dsia_rec.subject_matches} == {"MATH", "CS"}

    # 2. Arabizi profile for Business/Finance
    arabizi_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="BAC",
            bac_section="bac i9tisad",
            general_average=14.5,
            subjects=[
                SubjectGradeInput(subject_name="maliya", grade=16.5, coefficient=3),
                SubjectGradeInput(subject_name="i9tisad", grade=15.5, coefficient=3),
            ],
            interests=["maliya", "a3mal"],
            top_n=3,
        ),
    )
    assert arabizi_resp.normalized_bac_section == "ECONOMIE_GESTION"
    assert {r.program_code for r in arabizi_resp.recommendations[:2]} == {
        "ISB-LIC-FINANCE",
        "ISB-LIC-BUSINESS",
    }


@pytest.mark.asyncio
async def test_l1_and_l2_students_are_not_misclassified_as_bac_plus_3() -> None:
    db = InMemoryEligibilitySession()

    # 1. L1 student without explicit entry_track -> routed to 'bac', INELIGIBLE for Bac+3 tracks
    l1_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="L1",
            bac_section="Bac Mathématiques",
            diploma_specialty="Licence Informatique",
            general_average=14.0,
        ),
    )
    l1_verdicts = {g.program_code: g.verdict for g in l1_resp.gatekeeper_results}
    assert l1_resp.normalized_entry_track == "bac"
    assert l1_verdicts["ISB-MASTER-MGMT"] == "INELIGIBLE"
    assert l1_verdicts["ISA-ARCHI-2"] == "INELIGIBLE"
    assert l1_verdicts["IIT-ING-GLID"] == "ELIGIBLE"

    # 2. L2 student explicitly requesting entry_track="passerelle" or "licence" -> INELIGIBLE
    for forced_track in ("passerelle", "licence"):
        l2_resp = await evaluate_eligibility_and_compatibility(
            db,
            EligibilityEvaluationRequest(
                entry_track=forced_track,
                current_diploma_level="L2",
                diploma_specialty="Licence Informatique",
                general_average=15.0,
                target_program_codes=["IIT-ING-GLID", "ISB-MASTER-MGMT", "ISA-ARCHI-2"],
            ),
        )
        assert l2_resp.overall_status == "INELIGIBLE"
        assert l2_resp.recommendations == []
        for gk in l2_resp.gatekeeper_results:
            assert gk.verdict == "INELIGIBLE"
            assert any(
                c.rule_name == "min_degree_level" and c.passed is False for c in gk.rule_checks
            )


def test_parse_allowed_bac_sections_matches_seeded_catalog() -> None:
    assert set(parse_allowed_bac_sections("Baccalauréat Mathématiques / Sciences / Info")) == {
        "MATH",
        "SCIENCES_EXP",
        "INFORMATIQUE",
    }
    assert set(parse_allowed_bac_sections("Baccalauréat Mathématiques ou Sciences")) == {
        "MATH",
        "SCIENCES_EXP",
    }
    assert set(parse_allowed_bac_sections("Baccalauréat Économie / Gestion ou Maths")) == {
        "ECONOMIE_GESTION",
        "MATH",
    }
    assert set(parse_allowed_bac_sections("Baccalauréat toutes filières scientifiques")) == {
        "MATH",
        "SCIENCES_EXP",
        "INFORMATIQUE",
        "TECHNIQUE",
    }
    assert "ECONOMIE_GESTION" in parse_allowed_bac_sections(
        "Baccalauréat Économie / Gestion ou Général"
    )
    assert "SPORT" in parse_allowed_bac_sections("Baccalauréat toutes filières")


def test_classify_specialty_family_excludes_sciences_de_gestion_from_math_sci() -> None:
    assert _classify_specialty_family("Licence en Sciences de Gestion / Économie") == {
        "BUSINESS_ECO"
    }
    assert _classify_specialty_family("Licence Informatique ou équivalent (Bac+3)") == {
        "INFO_DATA"
    }
    assert _classify_specialty_family("Licence Data / Info / Mathématiques appliquées") == {
        "INFO_DATA",
        "MATH_SCI",
    }
    assert _classify_specialty_family("Diplôme 1er Cycle Architecture (Bac+3)") == {"ARCHI_DESIGN"}


# ---------------------------------------------------------------------------
# 2. 1.3_Gatekeeper Deterministic Prerequisite Filtering Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gatekeeper_bac_math_profile_and_advisor_top_tracks() -> None:
    db = InMemoryEligibilitySession()
    req = EligibilityEvaluationRequest(
        current_diploma_level="BAC",
        bac_section="Bac Mathématiques",
        general_average=15.5,
        subjects=[
            SubjectGradeInput(subject_name="Mathématiques", grade=17.5, coefficient=4),
            SubjectGradeInput(subject_name="Informatique", grade=18.0, coefficient=2),
            SubjectGradeInput(subject_name="Physique", grade=15.0, coefficient=4),
            SubjectGradeInput(subject_name="Anglais", grade=14.5, coefficient=1),
        ],
        interests=["ia", "logiciel"],
        top_n=3,
    )

    resp = await evaluate_eligibility_and_compatibility(db, req)

    assert resp.overall_status == "ELIGIBLE"
    assert resp.normalized_entry_track == "bac"
    assert resp.normalized_bac_section == "MATH"
    assert resp.total_programs_evaluated == 16

    verdict_by_code = {g.program_code: g for g in resp.gatekeeper_results}
    assert verdict_by_code["IIT-ING-GLID"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-DSIA"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-ARSI"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-PREPA"].verdict == "ELIGIBLE"
    assert verdict_by_code["ISB-LIC-FINANCE"].verdict == "ELIGIBLE"
    assert verdict_by_code["ISA-ARCHI-1"].verdict == "ELIGIBLE"

    # Bac+3-only programs must be deterministically INELIGIBLE citing min_degree_level
    assert verdict_by_code["ISB-MASTER-MGMT"].verdict == "INELIGIBLE"
    assert any(
        c.rule_name == "min_degree_level" and c.passed is False
        for c in verdict_by_code["ISB-MASTER-MGMT"].rule_checks
    )
    assert verdict_by_code["ISA-ARCHI-2"].verdict == "INELIGIBLE"
    assert verdict_by_code["ISA-ARCHI-2"].min_degree_level == "BAC+3 (LICENCE)"

    # 1.5_Advisor ranks top 3 eligible CS/AI tracks
    assert len(resp.recommendations) == 3
    top_codes = [r.program_code for r in resp.recommendations]
    assert "IIT-ING-DSIA" in top_codes
    assert "IIT-ING-GLID" in top_codes
    assert all(r.eligibility_verdict != "INELIGIBLE" for r in resp.recommendations)


@pytest.mark.asyncio
async def test_gatekeeper_bac_sciences_exp_profile() -> None:
    db = InMemoryEligibilitySession()
    req = EligibilityEvaluationRequest(
        current_diploma_level="BAC",
        bac_section="Sciences Expérimentales",
        general_average=13.0,
        subjects=[
            SubjectGradeInput(subject_name="Mathématiques", grade=14.0, coefficient=3),
            SubjectGradeInput(subject_name="Physique", grade=14.5, coefficient=4),
            SubjectGradeInput(subject_name="SVT", grade=15.0, coefficient=4),
        ],
        interests=["data", "energetique"],
        top_n=3,
    )

    resp = await evaluate_eligibility_and_compatibility(db, req)
    verdict_by_code = {g.program_code: g for g in resp.gatekeeper_results}

    assert resp.normalized_bac_section == "SCIENCES_EXP"
    assert verdict_by_code["IIT-ING-GLID"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-DSIA"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-ENER"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-PREPA"].verdict == "ELIGIBLE"
    # ISB-LIC-FINANCE strictly requires ECONOMIE_GESTION or MATH in seed_db.py
    assert verdict_by_code["ISB-LIC-FINANCE"].verdict == "INELIGIBLE"
    assert any(
        c.rule_name == "allowed_bac_sections" and c.passed is False
        for c in verdict_by_code["ISB-LIC-FINANCE"].rule_checks
    )


@pytest.mark.asyncio
async def test_gatekeeper_bac_informatique_and_prepa_entry_tracks() -> None:
    db = InMemoryEligibilitySession()

    # 1. Bac Informatique (13.0/20): GLID & LIC-INFO eligible; DSIA ineligible (strict PG rule)
    info_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="BAC",
            bac_section="Bac Informatique",
            general_average=13.0,
            subjects=[
                SubjectGradeInput(subject_name="Informatique", grade=16.5, coefficient=4),
                SubjectGradeInput(subject_name="Mathématiques", grade=13.5, coefficient=3),
            ],
            interests=["logiciel", "informatique"],
        ),
    )
    info_verdicts = {g.program_code: g.verdict for g in info_resp.gatekeeper_results}
    assert info_verdicts["IIT-ING-GLID"] == "ELIGIBLE"
    assert info_verdicts["IIT-LIC-INFO"] == "ELIGIBLE"
    assert info_verdicts["IIT-ING-INDUS"] == "ELIGIBLE"
    assert info_verdicts["IIT-ING-DSIA"] == "INELIGIBLE"
    assert info_verdicts["IIT-ING-ARSI"] == "INELIGIBLE"

    # 2. Prepa entry track (11.5/20): IIT engineering cycles with prepa track are ELIGIBLE
    prepa_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="PREPA",
            diploma_specialty="MP",
            general_average=11.5,
            interests=["reseaux", "logiciel"],
            school_scope="iit",
        ),
    )
    prepa_verdicts = {g.program_code: g.verdict for g in prepa_resp.gatekeeper_results}
    assert prepa_resp.normalized_entry_track == "prepa"
    assert prepa_verdicts["IIT-ING-GLID"] == "ELIGIBLE"
    assert prepa_verdicts["IIT-ING-ARSI"] == "ELIGIBLE"
    assert prepa_verdicts["IIT-ING-DSIA"] == "ELIGIBLE"
    assert prepa_verdicts["IIT-PREPA"] == "INELIGIBLE"


@pytest.mark.asyncio
async def test_gatekeeper_bac_eco_gestion_profile() -> None:
    db = InMemoryEligibilitySession()
    req = EligibilityEvaluationRequest(
        current_diploma_level="BAC",
        bac_section="Bac Économie et Gestion",
        general_average=14.5,
        subjects=[
            SubjectGradeInput(subject_name="Économie", grade=15.5, coefficient=3),
            SubjectGradeInput(subject_name="Gestion", grade=16.5, coefficient=3),
            SubjectGradeInput(subject_name="Mathématiques", grade=13.5, coefficient=2),
            SubjectGradeInput(subject_name="Anglais", grade=15.0, coefficient=1),
        ],
        interests=["finance", "business"],
        top_n=3,
    )

    resp = await evaluate_eligibility_and_compatibility(db, req)
    verdict_by_code = {g.program_code: g for g in resp.gatekeeper_results}

    assert resp.overall_status == "ELIGIBLE"
    assert resp.normalized_bac_section == "ECONOMIE_GESTION"

    # ISB licences + ISA Design open to Bac Eco/Gestion
    assert verdict_by_code["ISB-LIC-BUSINESS"].verdict == "ELIGIBLE"
    assert verdict_by_code["ISB-LIC-FINANCE"].verdict == "ELIGIBLE"
    assert verdict_by_code["ISB-LIC-MARKETING"].verdict == "ELIGIBLE"
    assert verdict_by_code["ISA-LIC-DESIGN"].verdict == "ELIGIBLE"

    # IIT Engineering, Prepa, Licence Info & ISA Archi 1 require scientific/tech sections
    for code in ("IIT-ING-GLID", "IIT-ING-DSIA", "IIT-ING-ARSI", "IIT-PREPA", "IIT-LIC-INFO"):
        assert verdict_by_code[code].verdict == "INELIGIBLE"
        assert any(
            c.rule_name == "allowed_bac_sections" and c.passed is False
            for c in verdict_by_code[code].rule_checks
        )
    assert verdict_by_code["ISA-ARCHI-1"].verdict == "INELIGIBLE"

    # Top recommendations must rank ISB Finance & Business first
    top_codes = [r.program_code for r in resp.recommendations]
    assert set(top_codes[:2]) == {"ISB-LIC-FINANCE", "ISB-LIC-BUSINESS"}
    # Ensure Gestion normalized to MANAGEMENT (not CS!)
    fin_rec = next(r for r in resp.recommendations if r.program_code == "ISB-LIC-FINANCE")
    gestion_match = next(m for m in fin_rec.subject_matches if m.subject_name == "Gestion")
    assert gestion_match.normalized_subject == "MANAGEMENT"
    assert gestion_match.relevant_to_program is True


@pytest.mark.asyncio
async def test_gatekeeper_bac_plus_3_passerelle_licence_informatique() -> None:
    db = InMemoryEligibilitySession()
    req = EligibilityEvaluationRequest(
        current_diploma_level="BAC+3",
        diploma_specialty="Licence Informatique",
        general_average=13.5,
        subjects=[
            SubjectGradeInput(subject_name="Algorithmes", grade=16.0, coefficient=3),
            SubjectGradeInput(subject_name="Bases de données", grade=15.5, coefficient=2),
            SubjectGradeInput(subject_name="Mathématiques", grade=14.0, coefficient=2),
        ],
        interests=["logiciel", "ia"],
        top_n=3,
    )

    resp = await evaluate_eligibility_and_compatibility(db, req)
    verdict_by_code = {g.program_code: g for g in resp.gatekeeper_results}

    assert resp.normalized_entry_track == "passerelle"
    assert verdict_by_code["IIT-ING-GLID"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-GLID"].passerelle_eligible is True
    assert verdict_by_code["IIT-ING-DSIA"].verdict == "ELIGIBLE"
    assert verdict_by_code["IIT-ING-DSIA"].passerelle_eligible is True
    # ISB-MASTER-MGMT has passerelle row "Diplôme Bac+3 équivalent avec entretien" (>= 12.0)
    assert verdict_by_code["ISB-MASTER-MGMT"].verdict == "ELIGIBLE"
    assert any(
        c.rule_name == "additional_requirement"
        for c in verdict_by_code["ISB-MASTER-MGMT"].rule_checks
    )

    # Bac-only tracks must fail with passerelle_eligible=False
    assert verdict_by_code["IIT-PREPA"].verdict == "INELIGIBLE"
    assert verdict_by_code["IIT-PREPA"].passerelle_eligible is False
    assert any(
        c.rule_name == "passerelle_eligible" and c.passed is False
        for c in verdict_by_code["IIT-PREPA"].rule_checks
    )

    # ISA-ARCHI-2 requires 1er Cycle Architecture -> specialty mismatch
    assert verdict_by_code["ISA-ARCHI-2"].verdict == "INELIGIBLE"
    assert any(
        c.rule_name == "diploma_specialty" and c.passed is False
        for c in verdict_by_code["ISA-ARCHI-2"].rule_checks
    )

    top_codes = [r.program_code for r in resp.recommendations]
    assert set(top_codes[:2]) == {"IIT-ING-GLID", "IIT-ING-DSIA"}


@pytest.mark.asyncio
async def test_gatekeeper_bac_plus_3_passerelle_licence_gestion_and_architecture() -> None:
    db = InMemoryEligibilitySession()

    # 1. Licence Sciences de Gestion (13.0/20) -> ISB Master eligible, IIT GLID/DSIA ineligible
    mgmt_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            entry_track="passerelle",
            diploma_specialty="Licence Sciences de Gestion",
            general_average=13.0,
            interests=["management"],
        ),
    )
    mgmt_verdicts = {g.program_code: g.verdict for g in mgmt_resp.gatekeeper_results}
    assert mgmt_verdicts["ISB-MASTER-MGMT"] == "ELIGIBLE"
    assert mgmt_verdicts["IIT-ING-GLID"] == "INELIGIBLE"
    assert mgmt_verdicts["IIT-ING-DSIA"] == "INELIGIBLE"
    assert mgmt_verdicts["ISA-ARCHI-2"] == "INELIGIBLE"

    # 2. Diplôme 1er Cycle Architecture (12.5/20) -> ISA-ARCHI-2 eligible
    archi_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            entry_track="passerelle",
            diploma_specialty="Diplôme 1er Cycle Architecture",
            general_average=12.5,
            interests=["architecture"],
        ),
    )
    archi_verdicts = {g.program_code: g.verdict for g in archi_resp.gatekeeper_results}
    assert archi_verdicts["ISA-ARCHI-2"] == "ELIGIBLE"
    assert archi_resp.recommendations[0].program_code == "ISA-ARCHI-2"


@pytest.mark.asyncio
async def test_gatekeeper_ineligible_low_average_and_borderline_conditional_review() -> None:
    db = InMemoryEligibilitySession()

    # Low average 8.5/20 -> INELIGIBLE everywhere (below minimum 10.0 - 1.0 borderline margin)
    low_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="BAC",
            bac_section="Bac Mathématiques",
            general_average=8.5,
        ),
    )
    assert low_resp.overall_status == "INELIGIBLE"
    assert low_resp.eligible_count == 0
    assert low_resp.conditional_review_count == 0
    assert low_resp.ineligible_count == 16
    assert low_resp.recommendations == []
    glid = next(g for g in low_resp.gatekeeper_results if g.program_code == "IIT-ING-GLID")
    assert any(
        c.rule_name == "min_average_threshold" and c.passed is False and c.source_document
        for c in glid.rule_checks
    )

    # Borderline average 11.5/20 against 12.0 threshold on IIT-ING-GLID -> CONDITIONAL_REVIEW
    borderline_resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="BAC",
            bac_section="Bac Informatique",
            general_average=11.5,
            target_program_codes=["IIT-ING-GLID"],
        ),
    )
    assert borderline_resp.overall_status == "CONDITIONAL_REVIEW"
    assert borderline_resp.conditional_review_count == 1
    assert borderline_resp.gatekeeper_results[0].verdict == "CONDITIONAL_REVIEW"
    assert len(borderline_resp.recommendations) == 1
    assert borderline_resp.recommendations[0].eligibility_verdict == "CONDITIONAL_REVIEW"


@pytest.mark.asyncio
async def test_gatekeeper_missing_profile_fields_triggers_conditional_review() -> None:
    db = InMemoryEligibilitySession()
    resp = await evaluate_eligibility_and_compatibility(
        db,
        EligibilityEvaluationRequest(
            current_diploma_level="BAC",
            school_scope="iit",
        ),
    )
    assert resp.overall_status == "CONDITIONAL_REVIEW"
    assert "general_average" in resp.missing_profile_fields
    assert "bac_section" in resp.missing_profile_fields
    assert resp.eligible_count == 0
    assert resp.conditional_review_count == 9


# ---------------------------------------------------------------------------
# 3. 1.5_Advisor score_compatibilite() Reproducibility, Breakdown & HITL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_advisor_score_reproducibility_breakdown_and_hitl_guard() -> None:
    db = InMemoryEligibilitySession()
    payload = EligibilityEvaluationRequest(
        current_diploma_level="BAC",
        bac_section="Bac Mathématiques",
        general_average=15.0,
        subjects=[
            SubjectGradeInput(subject_name="Mathématiques", grade=17.0, coefficient=4),
            SubjectGradeInput(subject_name="Informatique", grade=16.5, coefficient=2),
            SubjectGradeInput(subject_name="Physique", grade=14.5, coefficient=4),
        ],
        interests=["ia", "data"],
        top_n=3,
    )

    first = await evaluate_eligibility_and_compatibility(db, payload)
    second = await evaluate_eligibility_and_compatibility(db, payload)

    assert first.model_dump() == second.model_dump()

    # Criterion weights must sum strictly to 1.00
    assert pytest.approx(
        WEIGHT_SUBJECT_ALIGNMENT
        + WEIGHT_GENERAL_AVERAGE
        + WEIGHT_DOMAIN_INTERESTS
        + WEIGHT_ELIGIBILITY_ALIGNMENT,
        abs=1e-9,
    ) == 1.0

    forbidden_hitl_verdicts = {"ADMITTED", "WAITLIST", "REJECTED"}
    assert first.overall_status not in forbidden_hitl_verdicts
    assert "NAU Responsable" in first.hitl_notice

    for rec in first.recommendations:
        assert 0.0 <= rec.compatibility_score <= 100.0
        assert rec.eligibility_verdict not in forbidden_hitl_verdicts
        assert len(rec.score_breakdown) == 4
        assert pytest.approx(sum(c.weight for c in rec.score_breakdown), abs=1e-9) == 1.0
        recomputed = round(sum(c.weighted_points for c in rec.score_breakdown), 1)
        assert rec.compatibility_score == recomputed
        assert rec.explanation

    for gk in first.gatekeeper_results:
        assert gk.verdict not in forbidden_hitl_verdicts


def test_direct_score_compatibilite_unit_behavior() -> None:
    programs, prereqs = _build_seeded_catalog()
    dsia = next(p for p in programs if p.code == "IIT-ING-DSIA")
    dsia_prereqs = [pr for pr in prereqs if pr.program_id == dsia.id]

    gk = evaluate_program_eligibility(
        dsia,
        dsia_prereqs,
        entry_track="bac",
        bac_section="MATH",
        diploma_specialty=None,
        candidate_average=16.0,
    )
    assert gk.verdict == "ELIGIBLE"

    high = score_compatibilite(
        dsia,
        gk,
        general_average=16.0,
        subjects=[
            SubjectGradeInput(subject_name="Informatique", grade=18.5, coefficient=2),
            SubjectGradeInput(subject_name="Mathématiques", grade=17.5, coefficient=4),
        ],
        interests=["ia", "data"],
    )
    low_interest = score_compatibilite(
        dsia,
        gk,
        general_average=13.0,
        subjects=[
            SubjectGradeInput(subject_name="Français", grade=12.0, coefficient=1),
        ],
        interests=["marketing"],
    )
    assert high.compatibility_score > low_interest.compatibility_score
    assert high.compatibility_score >= 85.0


# ---------------------------------------------------------------------------
# 4. REST Endpoint POST /api/v1/orientation/evaluate-eligibility (Give-or-Keep & RBAC)
# ---------------------------------------------------------------------------


def _make_test_client_with_db(fake_db: InMemoryEligibilitySession) -> TestClient:
    async def _override_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_endpoint_anonymous_visitor_give_or_keep_and_401_on_candidate_id() -> None:
    fake_db = InMemoryEligibilitySession()
    try:
        with _make_test_client_with_db(fake_db) as test_client:
            # 1. Anonymous VISITOR evaluation succeeds (Give-or-Keep)
            resp = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                json={
                    "current_diploma_level": "BAC",
                    "bac_section": "Bac Mathématiques",
                    "general_average": 14.5,
                    "interests": ["logiciel"],
                    "school_scope": "iit",
                    "top_n": 2,
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["overall_status"] == "ELIGIBLE"
            assert body["total_programs_evaluated"] == 9
            assert len(body["recommendations"]) == 2
            assert "RateLimit-Remaining" in resp.headers

            # 2. Anonymous request supplying candidate_id must be rejected with 401
            resp_401 = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                json={"candidate_id": str(uuid.uuid4())},
            )
            assert resp_401.status_code == 401

            # 3. Invalid grade > grade_scale rejected with 422
            resp_422 = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                json={
                    "bac_section": "Bac Mathématiques",
                    "subjects": [{"subject_name": "Maths", "grade": 25.0, "grade_scale": 20.0}],
                },
            )
            assert resp_422.status_code == 422
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_endpoint_student_hydration_and_anti_idor_and_responsable_school_scope() -> None:
    own_cand_id = uuid.uuid4()
    other_cand_id = uuid.uuid4()
    unassigned_cand_id = uuid.uuid4()
    unknown_cand_id = uuid.uuid4()

    own_cand = Candidate(
        id=own_cand_id,
        candidate_number="NAU-2026-0001",
        email="etudiant.iit@test.tn",
        status="AUTHENTICATED",
        school_target="iit",
        owner="JARVIS",
    )
    other_cand = Candidate(
        id=other_cand_id,
        candidate_number="NAU-2026-0002",
        email="etudiant.isb@test.tn",
        status="AUTHENTICATED",
        school_target="isb",
        owner="JARVIS",
    )
    unassigned_cand = Candidate(
        id=unassigned_cand_id,
        candidate_number="NAU-2026-0003",
        email="etudiant.unassigned@test.tn",
        status="AUTHENTICATED",
        school_target=None,
        owner="JARVIS",
    )
    # Mirror seed_db.py CAND-2026-0001 singular {"interet": "IA"} format
    own_profile = CandidateProfile(
        candidate_id=own_cand_id,
        current_education_level="BAC",
        current_specialty="Bac Mathématiques",
        declared_overall_avg=Decimal("15.25"),
        facts={"bac_section": "Bac Mathématiques", "interet": "IA"},
    )
    own_grades = [
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=own_cand_id,
            diploma_stage="BAC",
            subject_name="Mathématiques",
            grade_value=Decimal("17.50"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("4.00"),
            entry_source="VLM_CONFIRMED",
        ),
        DeclaredGrade(
            id=uuid.uuid4(),
            candidate_id=own_cand_id,
            diploma_stage="BAC",
            subject_name="Informatique",
            grade_value=Decimal("18.00"),
            grade_scale=Decimal("20.00"),
            coefficient=Decimal("2.00"),
            entry_source="VLM_CONFIRMED",
        ),
    ]

    fake_db = InMemoryEligibilitySession(
        candidates=[own_cand, other_cand, unassigned_cand],
        profiles=[own_profile],
        grades=own_grades,
    )

    student_token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="student",
        candidate_id=str(own_cand_id),
    )
    resp_iit_token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="responsable",
        school_scope="iit",
    )
    resp_no_scope_token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="responsable",
        school_scope=None,
    )
    admin_token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="admin",
    )
    rh_token = create_access_token(
        account_id=str(uuid.uuid4()),
        role="rh",
    )

    try:
        with _make_test_client_with_db(fake_db) as test_client:
            # 1. Student accessing own candidate_id hydrates profile, VLM grades & singular interet
            ok_resp = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {student_token}"},
                json={"candidate_id": str(own_cand_id), "top_n": 3},
            )
            assert ok_resp.status_code == 200, ok_resp.text
            body = ok_resp.json()
            assert body["overall_status"] == "ELIGIBLE"
            assert body["normalized_bac_section"] == "MATH"
            assert body["evaluated_average"] == 15.25
            assert len(body["recommendations"]) == 3
            dsia_rec = next(
                r for r in body["recommendations"] if r["program_code"] == "IIT-ING-DSIA"
            )
            interest_crit = next(
                c for c in dsia_rec["score_breakdown"] if c["criterion"] == "domain_interests"
            )
            assert interest_crit["raw_score"] >= 90.0

            # 2. Student attempting cross-candidate IDOR -> 403 Forbidden
            idor_resp = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {student_token}"},
                json={"candidate_id": str(other_cand_id)},
            )
            assert idor_resp.status_code == 403

            # 3. Responsable scoped to IIT accessing IIT candidate with school_scope="all"
            #    is constrained strictly to IIT programs (9 programs, all iit)
            staff_ok = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {resp_iit_token}"},
                json={"candidate_id": str(own_cand_id), "school_scope": "all"},
            )
            assert staff_ok.status_code == 200
            staff_body = staff_ok.json()
            assert staff_body["total_programs_evaluated"] == 9
            assert all(g["school_code"] == "iit" for g in staff_body["gatekeeper_results"])

            # 4. Responsable scoped to IIT requesting school_scope="isb" -> 403 Forbidden
            staff_cross_scope = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {resp_iit_token}"},
                json={
                    "bac_section": "Bac Mathématiques",
                    "general_average": 14.0,
                    "school_scope": "isb",
                },
            )
            assert staff_cross_scope.status_code == 403

            # 5. Responsable scoped to IIT accessing ISB candidate -> 403 Forbidden
            staff_cross = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {resp_iit_token}"},
                json={"candidate_id": str(other_cand_id)},
            )
            assert staff_cross.status_code == 403

            # 6. Fail-closed: Responsable accessing unassigned candidate (school_target=None) -> 403
            staff_unassigned = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {resp_iit_token}"},
                json={"candidate_id": str(unassigned_cand_id)},
            )
            assert staff_unassigned.status_code == 403

            # 7. Responsable missing school_scope fails closed -> 403 Forbidden
            staff_no_scope = test_client.post(
                "/api/v1/orientation/evaluate-eligibility",
                headers={"Authorization": f"Bearer {resp_no_scope_token}"},
                json={"candidate_id": str(own_cand_id)},
            )
            assert staff_no_scope.status_code == 403

            # 8. Consistent 404 on unknown candidate_id across all staff roles (admin, rh, resp)
            for token in (admin_token, rh_token, resp_iit_token):
                not_found = test_client.post(
                    "/api/v1/orientation/evaluate-eligibility",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"candidate_id": str(unknown_cand_id)},
                )
                assert not_found.status_code == 404
    finally:
        app.dependency_overrides.pop(get_db, None)
