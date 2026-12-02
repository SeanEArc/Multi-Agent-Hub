"""add access level to sessions

Revision 7: the session's access level (project, ask, auto, full); null means the Settings default. A plain ADD/DROP
COLUMN, never a batch rebuild: rebuilding sessions would cascade-delete its stints and events.

Revision ID: c8a2f4e61d37
Revises: b7e41c2d9a10
Create Date: 2026-12-01 10:00:00
"""

from collections.abc import Sequence

from alembic import op


revision: str = 'c8a2f4e61d37'
down_revision: str | None = 'b7e41c2d9a10'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE sessions ADD COLUMN access_level VARCHAR(32)")


def downgrade() -> None:
    op.execute("ALTER TABLE sessions DROP COLUMN access_level")
