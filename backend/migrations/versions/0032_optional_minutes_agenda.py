"""Allow structured minutes discussions without an agenda."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032_optional_minutes_agenda"
down_revision: str | None = "0031_super_admin_account_management"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _set_agenda_nullable(*, nullable: bool) -> None:
    connection = op.get_bind()
    dialect = connection.dialect.name
    preserved_triggers = (
        connection.execute(
            sa.text(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'minutes_discussions' AND sql IS NOT NULL"
            )
        )
        .scalars()
        .all()
        if dialect == "sqlite"
        else []
    )
    with op.batch_alter_table(
        "minutes_discussions",
        recreate="always" if dialect == "sqlite" else "auto",
    ) as batch:
        batch.alter_column(
            "agenda_id",
            existing_type=sa.Uuid(),
            nullable=nullable,
        )
    for trigger_sql in preserved_triggers:
        op.execute(sa.text(trigger_sql))


def upgrade() -> None:
    _set_agenda_nullable(nullable=True)


def downgrade() -> None:
    null_agenda_count = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM minutes_discussions WHERE agenda_id IS NULL"))
        .scalar_one()
    )
    if null_agenda_count:
        raise RuntimeError(
            "Cannot require agenda references while agenda-less minutes discussions exist"
        )
    _set_agenda_nullable(nullable=False)
