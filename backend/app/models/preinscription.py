"""Central pre-inscription records linked to school-isolated dossiers."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UUIDPrimaryKeyMixin


class Preinscription(UUIDPrimaryKeyMixin, Base):
    """Canonical submission record; dossier_id targets one of three school schemas."""

    __tablename__ = "preinscription"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PREINSCRIBED', 'QCM_DONE', 'SCHEDULED', "
            "'INTERVIEWED', 'DECIDED', 'WITHDRAWN')",
            name="preinscription_status_valid",
        ),
        UniqueConstraint(
            "candidate_id",
            "school_code",
            name="uq_preinscription_candidate_school",
        ),
        UniqueConstraint(
            "school_code",
            "dossier_id",
            name="uq_preinscription_school_dossier",
        ),
        Index(
            "idx_preinscription_candidate_submitted",
            "candidate_id",
            "submitted_at",
        ),
        {"schema": "core"},
    )

    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("core.candidate.id", ondelete="CASCADE"),
        nullable=False,
    )
    program_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("core.program.id", ondelete="RESTRICT"),
        nullable=False,
    )
    school_code: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("core.school.code", ondelete="RESTRICT"),
        nullable=False,
    )
    dossier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=text("'PREINSCRIBED'"),
    )
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
    )
