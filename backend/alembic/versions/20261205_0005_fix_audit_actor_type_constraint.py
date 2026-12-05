"""Remove the stale audit actor check constraint left by the initial schema."""

from collections.abc import Sequence

from alembic import op

revision: str = "20261205_0005"
down_revision: str | Sequence[str] | None = "20261205_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_AUDIT_ACTOR_TYPES = """
    actor_type IN (
        'VISITOR',
        'CANDIDATE',
        'VISITEUR',
        'CANDIDAT',
        'STUDENT',
        'RH',
        'RESPONSABLE',
        'DIRECTION',
        'ADMIN',
        'VISION',
        'JARVIS',
        'SYSTEM'
    )
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE core.audit_log "
        "DROP CONSTRAINT IF EXISTS ck_audit_log_audit_actor_type_valid"
    )
    op.execute(
        "ALTER TABLE core.audit_log "
        "DROP CONSTRAINT IF EXISTS audit_actor_type_valid"
    )
    op.execute(
        f"ALTER TABLE core.audit_log "
        f"ADD CONSTRAINT audit_actor_type_valid CHECK ({_AUDIT_ACTOR_TYPES})"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE core.audit_log "
        "DROP CONSTRAINT IF EXISTS audit_actor_type_valid"
    )
    op.execute(
        "ALTER TABLE core.audit_log "
        "DROP CONSTRAINT IF EXISTS ck_audit_log_audit_actor_type_valid"
    )
    op.execute(
        f"ALTER TABLE core.audit_log "
        f"ADD CONSTRAINT audit_actor_type_valid CHECK ({_AUDIT_ACTOR_TYPES})"
    )
