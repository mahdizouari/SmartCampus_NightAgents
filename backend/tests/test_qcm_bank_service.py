"""Schema, coverage, filtering, and balanced-sampling tests for the SA-86 QCM bank."""

import json
from collections import Counter

import pytest

from app.models.base import SCHOOL_CODES
from app.services.qcm_bank_service import (
    QCM_BANK_PATH,
    QCM_CATEGORIES,
    QCM_DIFFICULTIES,
    QCM_FILIERES_BY_SCHOOL,
    QcmBankError,
    load_question_bank,
    query_question_bank,
    sample_session_questions,
)

VERIFIED_ANSWER_KEYS = {
    "iit-logical-reasoning-easy-01": "C",
    "iit-logical-reasoning-easy-02": "A",
    "iit-logical-reasoning-medium-01": "C",
    "iit-logical-reasoning-hard-01": "C",
    "iit-logical-reasoning-hard-02": "D",
    "iit-domain-prerequisites-easy-01": "C",
    "iit-domain-prerequisites-medium-01": "B",
    "iit-domain-prerequisites-medium-02": "D",
    "iit-domain-prerequisites-hard-01": "C",
    "iit-domain-prerequisites-hard-02": "A",
    "iit-academic-motivation-easy-01": "B",
    "iit-academic-motivation-easy-02": "D",
    "iit-academic-motivation-medium-01": "A",
    "iit-academic-motivation-medium-02": "C",
    "iit-academic-motivation-hard-01": "A",
    "isb-logical-reasoning-easy-01": "A",
    "isb-logical-reasoning-easy-02": "C",
    "isb-logical-reasoning-medium-01": "D",
    "isb-logical-reasoning-hard-01": "B",
    "isb-logical-reasoning-hard-02": "C",
    "isb-domain-prerequisites-easy-01": "B",
    "isb-domain-prerequisites-medium-01": "A",
    "isb-domain-prerequisites-medium-02": "A",
    "isb-domain-prerequisites-hard-01": "D",
    "isb-domain-prerequisites-hard-02": "A",
    "isb-academic-motivation-easy-01": "C",
    "isb-academic-motivation-easy-02": "A",
    "isb-academic-motivation-medium-01": "B",
    "isb-academic-motivation-medium-02": "D",
    "isb-academic-motivation-hard-01": "B",
    "isa-logical-reasoning-easy-01": "A",
    "isa-logical-reasoning-easy-02": "B",
    "isa-logical-reasoning-medium-01": "C",
    "isa-logical-reasoning-hard-01": "D",
    "isa-logical-reasoning-hard-02": "A",
    "isa-domain-prerequisites-easy-01": "C",
    "isa-domain-prerequisites-medium-01": "A",
    "isa-domain-prerequisites-medium-02": "B",
    "isa-domain-prerequisites-hard-01": "D",
    "isa-domain-prerequisites-hard-02": "C",
    "isa-academic-motivation-easy-01": "D",
    "isa-academic-motivation-easy-02": "A",
    "isa-academic-motivation-medium-01": "B",
    "isa-academic-motivation-medium-02": "C",
    "isa-academic-motivation-hard-01": "D",
}


def test_question_bank_is_valid_and_balanced_across_schools_categories_and_difficulty():
    bank = load_question_bank()

    assert bank.metadata.approval_status == "DRAFT_REQUIRES_NAU_APPROVAL"
    assert len(bank.questions) == 45
    assert len({question.id for question in bank.questions}) == len(bank.questions)
    assert {
        question.id: question.correct_option for question in bank.questions
    } == VERIFIED_ANSWER_KEYS

    expected_filiere_counts = {
        "iit": {"engineering": 5, "computer_science": 5, "prepa": 5},
        "isb": {"business": 5, "finance": 5, "management": 5},
        "isa": {"architecture": 8, "design": 7},
    }
    for school_code in SCHOOL_CODES:
        questions = [item for item in bank.questions if item.school_code == school_code]
        assert len(questions) == 15
        assert Counter(item.filiere for item in questions) == expected_filiere_counts[
            school_code
        ]
        assert Counter(item.track_category for item in questions) == dict.fromkeys(
            QCM_CATEGORIES,
            5,
        )
        assert Counter(item.difficulty for item in questions) == dict.fromkeys(
            QCM_DIFFICULTIES,
            5,
        )
        assert {
            (item.track_category, item.difficulty) for item in questions
        } == {
            (category, difficulty)
            for category in QCM_CATEGORIES
            for difficulty in QCM_DIFFICULTIES
        }
        for filiere in QCM_FILIERES_BY_SCHOOL[school_code]:
            filiere_questions = [
                item for item in questions if item.filiere == filiere
            ]
            assert {item.track_category for item in filiere_questions} == set(QCM_CATEGORIES)
            assert {item.difficulty for item in filiere_questions} == set(QCM_DIFFICULTIES)
        for question in questions:
            assert set(question.options) == {"A", "B", "C", "D"}
            assert len({option.strip().casefold() for option in question.options.values()}) == 4
            assert question.correct_option in question.options
            assert question.explanation.strip()


@pytest.mark.parametrize("question_count", range(5, 11))
@pytest.mark.parametrize("school_code", SCHOOL_CODES)
@pytest.mark.parametrize("seed", [0, 42, 99])
def test_session_sampling_is_scoped_balanced_deterministic_and_hides_answer_keys(
    school_code: str,
    question_count: int,
    seed: int,
):
    first = sample_session_questions(
        school_code=school_code,
        question_count=question_count,
        seed=seed,
    )
    second = sample_session_questions(
        school_code=school_code,
        question_count=question_count,
        seed=seed,
    )

    assert first == second
    assert len(first) == question_count
    assert len({question.id for question in first}) == question_count
    assert {question.school_code for question in first} == {school_code}
    for field in ("filiere", "track_category", "difficulty"):
        counts = Counter(getattr(question, field) for question in first)
        expected_values = (
            QCM_FILIERES_BY_SCHOOL[school_code]
            if field == "filiere"
            else QCM_CATEGORIES
            if field == "track_category"
            else QCM_DIFFICULTIES
        )
        assert set(counts) == set(expected_values)
        assert max(counts.values()) - min(counts.values()) <= 1
    assert all(
        "correct_option" not in question.model_dump()
        and "explanation" not in question.model_dump()
        for question in first
    )


def test_query_filters_by_school_category_and_difficulty():
    questions = query_question_bank(
        school_code="isb",
        filiere="finance",
        track_category="domain_prerequisites",
        difficulty="medium",
    )

    assert len(questions) == 2
    assert all(
        question.school_code == "isb"
        and question.filiere == "finance"
        and question.track_category == "domain_prerequisites"
        and question.difficulty == "medium"
        for question in questions
    )


@pytest.mark.parametrize(
    ("school_code", "question_count"),
    [("unknown", 5), ("iit", 4), ("iit", 11)],
)
def test_invalid_school_or_session_size_is_rejected(school_code: str, question_count: int):
    with pytest.raises(ValueError):
        sample_session_questions(school_code=school_code, question_count=question_count)


def test_loader_rejects_duplicate_answer_options(tmp_path):
    payload = json.loads(QCM_BANK_PATH.read_text(encoding="utf-8"))
    payload["questions"][0]["options"]["B"] = payload["questions"][0]["options"]["A"]
    invalid_bank = tmp_path / "invalid_qcm_question_bank.json"
    invalid_bank.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(QcmBankError, match="failed schema or coverage validation"):
        load_question_bank(invalid_bank)


def test_query_rejects_filiere_that_does_not_belong_to_school():
    with pytest.raises(ValueError, match="Unsupported filiere"):
        query_question_bank(school_code="iit", filiere="finance")
