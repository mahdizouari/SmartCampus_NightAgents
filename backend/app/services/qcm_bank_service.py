"""Load, validate, query, and safely sample the draft SA-86 question bank."""

from __future__ import annotations

import json
from collections import Counter
from itertools import combinations
from pathlib import Path
from random import Random
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.models.base import SCHOOL_CODES

QcmCategory = Literal["logical_reasoning", "domain_prerequisites", "academic_motivation"]
QcmDifficulty = Literal["easy", "medium", "hard"]
QcmFiliere = Literal[
    "engineering",
    "computer_science",
    "prepa",
    "business",
    "finance",
    "management",
    "architecture",
    "design",
]
QcmOptionKey = Literal["A", "B", "C", "D"]
QcmSchoolCode = Literal["iit", "isb", "isa"]

QCM_BANK_PATH = Path(__file__).resolve().parents[1] / "data" / "qcm_question_bank.json"
QCM_FILIERES_BY_SCHOOL: dict[str, tuple[str, ...]] = {
    "iit": ("engineering", "computer_science", "prepa"),
    "isb": ("business", "finance", "management"),
    "isa": ("architecture", "design"),
}
QCM_CATEGORIES: tuple[str, ...] = (
    "logical_reasoning",
    "domain_prerequisites",
    "academic_motivation",
)
QCM_DIFFICULTIES: tuple[str, ...] = ("easy", "medium", "hard")
_OPTION_KEYS = frozenset({"A", "B", "C", "D"})


class QcmBankError(RuntimeError):
    """Raised when the configured question bank cannot be loaded or validated."""


class QcmQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    school_code: QcmSchoolCode
    filiere: QcmFiliere
    track_category: QcmCategory
    difficulty: QcmDifficulty
    question_text: str = Field(min_length=10)
    options: dict[QcmOptionKey, str] = Field(min_length=4, max_length=4)
    correct_option: QcmOptionKey
    explanation: str = Field(min_length=12)

    @model_validator(mode="after")
    def validate_options(self) -> QcmQuestion:
        if set(self.options) != _OPTION_KEYS:
            raise ValueError("Each question must define exactly the A, B, C, and D options.")
        normalized_options = {option.strip().casefold() for option in self.options.values()}
        if len(normalized_options) != 4 or "" in normalized_options:
            raise ValueError("Each question must have four distinct, non-empty options.")
        if self.correct_option not in self.options:
            raise ValueError("The correct option must reference one of the four options.")
        return self


class QcmBankMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    approval_status: Literal["DRAFT_REQUIRES_NAU_APPROVAL"]
    language: Literal["fr"]
    content_notice: Literal[
        "Questions génériques de culture académique, non représentatives des prérequis officiels "
        "d'admission à la NAU. Validation par l'Administration NAU requise "
        "avant usage en production."
    ]


class QcmQuestionBank(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metadata: QcmBankMetadata
    questions: tuple[QcmQuestion, ...] = Field(min_length=30, max_length=45)

    @model_validator(mode="after")
    def validate_bank_coverage(self) -> QcmQuestionBank:
        question_ids = [question.id for question in self.questions]
        if len(question_ids) != len(set(question_ids)):
            raise ValueError("Question IDs must be unique.")

        for school_code in SCHOOL_CODES:
            school_questions = [
                question for question in self.questions if question.school_code == school_code
            ]
            if len(school_questions) < 10:
                raise ValueError(
                    f"School '{school_code}' needs at least 10 questions "
                    "for a 5-10 question session."
                )
            categories = {question.track_category for question in school_questions}
            if categories != set(QCM_CATEGORIES):
                raise ValueError(f"School '{school_code}' must cover every QCM category.")
            difficulties = {question.difficulty for question in school_questions}
            if difficulties != set(QCM_DIFFICULTIES):
                raise ValueError(f"School '{school_code}' must cover every difficulty tier.")
            category_difficulty_cells = {
                (question.track_category, question.difficulty) for question in school_questions
            }
            expected_cells = {
                (category, difficulty)
                for category in QCM_CATEGORIES
                for difficulty in QCM_DIFFICULTIES
            }
            if category_difficulty_cells != expected_cells:
                raise ValueError(
                    f"School '{school_code}' must cover every category and difficulty combination."
                )
            expected_filieres = set(QCM_FILIERES_BY_SCHOOL[school_code])
            school_filieres = {question.filiere for question in school_questions}
            if school_filieres != expected_filieres:
                raise ValueError(f"School '{school_code}' must cover every listed filiere.")

            for filiere in expected_filieres:
                filiere_questions = [
                    question
                    for question in school_questions
                    if question.filiere == filiere
                ]
                if len(filiere_questions) < 5:
                    raise ValueError(
                        f"Filiere '{filiere}' needs at least five questions."
                    )
                if {question.track_category for question in filiere_questions} != set(
                    QCM_CATEGORIES
                ):
                    raise ValueError(f"Filiere '{filiere}' must cover every QCM category.")
                if {question.difficulty for question in filiere_questions} != set(
                    QCM_DIFFICULTIES
                ):
                    raise ValueError(f"Filiere '{filiere}' must cover every difficulty tier.")
        return self


class QcmSessionQuestion(BaseModel):
    """Candidate-facing projection that deliberately excludes the answer key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    school_code: QcmSchoolCode
    filiere: QcmFiliere
    track_category: QcmCategory
    difficulty: QcmDifficulty
    question_text: str
    options: dict[QcmOptionKey, str]


def load_question_bank(path: Path | None = None) -> QcmQuestionBank:
    """Read the JSON source of truth and fail explicitly if its schema is invalid."""
    bank_path = path or QCM_BANK_PATH
    try:
        payload = json.loads(bank_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QcmBankError(f"Unable to read QCM question bank at '{bank_path}'.") from exc

    try:
        return QcmQuestionBank.model_validate(payload)
    except ValidationError as exc:
        raise QcmBankError("QCM question bank failed schema or coverage validation.") from exc


def query_question_bank(
    *,
    school_code: str,
    filiere: str | None = None,
    track_category: str | None = None,
    difficulty: str | None = None,
    path: Path | None = None,
) -> tuple[QcmQuestion, ...]:
    """Return answer-key-bearing questions filtered for trusted backend use."""
    if school_code not in SCHOOL_CODES:
        raise ValueError(f"Unsupported school_code '{school_code}'.")
    if filiere is not None and filiere not in QCM_FILIERES_BY_SCHOOL[school_code]:
        raise ValueError(f"Unsupported filiere '{filiere}' for school '{school_code}'.")
    if track_category is not None and track_category not in QCM_CATEGORIES:
        raise ValueError(f"Unsupported track_category '{track_category}'.")
    if difficulty is not None and difficulty not in QCM_DIFFICULTIES:
        raise ValueError(f"Unsupported difficulty '{difficulty}'.")

    bank = load_question_bank(path)
    return tuple(
        question
        for question in bank.questions
        if question.school_code == school_code
        and (filiere is None or question.filiere == filiere)
        and (track_category is None or question.track_category == track_category)
        and (difficulty is None or question.difficulty == difficulty)
    )


def sample_session_questions(
    *,
    school_code: str,
    question_count: int = 8,
    seed: int | None = None,
    path: Path | None = None,
) -> tuple[QcmSessionQuestion, ...]:
    """Select 5-10 scoped questions while balancing category and difficulty."""
    if question_count < 5 or question_count > 10:
        raise ValueError("question_count must be between 5 and 10.")

    questions = list(query_question_bank(school_code=school_code, path=path))
    if len(questions) < question_count:
        raise QcmBankError(
            f"School '{school_code}' has fewer than {question_count} available questions."
        )

    def has_balanced_distribution(
        values: tuple[str, ...],
        expected_values: tuple[str, ...],
    ) -> bool:
        counts = Counter(values)
        return (
            set(counts) == set(expected_values)
            and max(counts.values()) - min(counts.values()) <= 1
        )

    balanced_selections = [
        selection
        for selection in combinations(questions, question_count)
        if has_balanced_distribution(
            tuple(question.filiere for question in selection),
            QCM_FILIERES_BY_SCHOOL[school_code],
        )
        and has_balanced_distribution(
            tuple(question.track_category for question in selection),
            QCM_CATEGORIES,
        )
        and has_balanced_distribution(
            tuple(question.difficulty for question in selection),
            QCM_DIFFICULTIES,
        )
    ]
    if not balanced_selections:
        raise QcmBankError(
            f"School '{school_code}' has no balanced {question_count}-question session."
        )

    rng = Random(seed)
    selected = list(rng.choice(balanced_selections))
    rng.shuffle(selected)

    return tuple(
        QcmSessionQuestion(
            id=question.id,
            school_code=question.school_code,
            filiere=question.filiere,
            track_category=question.track_category,
            difficulty=question.difficulty,
            question_text=question.question_text,
            options=dict(question.options),
        )
        for question in selected
    )
