"""Create canonical candidate pre-inscriptions with school-scoped RLS."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261205_0004"
down_revision: str | Sequence[str] | None = "20261127_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CANDIDATE_CLAIM = "NULLIF(current_setting('request.jwt.claim.candidate_id', true), '')::uuid"
_SCHOOL_CLAIM = "NULLIF(current_setting('request.jwt.claim.school', true), '')"


def upgrade() -> None:
    op.create_table(
        "preinscription",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("candidate_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("program_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("school_code", sa.String(length=16), nullable=False),
        sa.Column("dossier_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'PREINSCRIBED'"),
        ),
        sa.Column(
            "submitted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint(
            "status IN ('PREINSCRIBED', 'QCM_DONE', 'SCHEDULED', "
            "'INTERVIEWED', 'DECIDED', 'WITHDRAWN')",
            name="ck_preinscription_preinscription_status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["core.candidate.id"],
            name="fk_preinscription_candidate_id_candidate",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["program_id"],
            ["core.program.id"],
            name="fk_preinscription_program_id_program",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["school_code"],
            ["core.school.code"],
            name="fk_preinscription_school_code_school",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_preinscription"),
        sa.UniqueConstraint(
            "candidate_id",
            "school_code",
            name="uq_preinscription_candidate_school",
        ),
        sa.UniqueConstraint(
            "school_code",
            "dossier_id",
            name="uq_preinscription_school_dossier",
        ),
        schema="core",
    )
    op.create_index(
        "idx_preinscription_candidate_submitted",
        "preinscription",
        ["candidate_id", "submitted_at"],
        schema="core",
    )
    op.execute("ALTER TABLE core.preinscription ENABLE ROW LEVEL SECURITY")
    op.execute("GRANT SELECT, INSERT ON core.preinscription TO authenticated_student")
    op.execute("GRANT SELECT ON core.preinscription TO human_rh, nau_responsable")
    op.execute(
        f"""
        CREATE POLICY student_own_preinscription ON core.preinscription
            FOR ALL TO authenticated_student
            USING (candidate_id = {_CANDIDATE_CLAIM})
            WITH CHECK (candidate_id = {_CANDIDATE_CLAIM})
        """
    )
    op.execute(
        """
        CREATE POLICY rh_read_preinscription ON core.preinscription
            FOR SELECT TO human_rh USING (TRUE)
        """
    )
    op.execute(
        f"""
        CREATE POLICY responsable_school_preinscription ON core.preinscription
            FOR SELECT TO nau_responsable
            USING (school_code = {_SCHOOL_CLAIM})
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'direction') THEN
                EXECUTE 'GRANT SELECT ON core.preinscription TO direction';
                EXECUTE 'CREATE POLICY direction_read_preinscription ON core.preinscription
                    FOR SELECT TO direction USING (TRUE)';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_admin') THEN
                EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE
                    ON core.preinscription TO platform_admin';
                EXECUTE 'CREATE POLICY admin_all_preinscription ON core.preinscription
                    FOR ALL TO platform_admin USING (TRUE) WITH CHECK (TRUE)';
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_table("preinscription", schema="core")
