"""Allow audited system-actor Super Admin password recovery."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033_break_glass_recovery"
down_revision: str | None = "0032_optional_minutes_agenda"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MEETING_ACTIONS = (
    "'meeting.status_changed', 'meeting.metadata_updated', 'meeting.agenda_changed', "
    "'meeting.participant_changed', 'meeting.notetaker_handover_requested', "
    "'meeting.notetaker_handover_approved', 'minutes.revised'"
)
_BRIEF_ACTIONS = (
    "'decision_brief.saved', 'decision_brief.submitted', 'decision_brief.withdrawn', "
    "'decision_brief.approved', 'decision_brief.rejected'"
)
_ACTION_ITEM_ACTIONS = (
    "'action_item.created', 'action_item.assignment_changed', 'action_item.status_changed', "
    "'action_item.updated', 'action_item.deleted'"
)
_USER_ACTIONS = (
    "'user.created', 'user.updated', 'user.deactivated', 'user.reactivated', "
    "'user.password_reset', 'user.password_changed', 'user.password_recovered', "
    "'user.provisioned'"
)
_USER_ACTIONS_WITHOUT_RECOVERY = (
    "'user.created', 'user.updated', 'user.deactivated', 'user.reactivated', "
    "'user.password_reset', 'user.password_changed', 'user.provisioned'"
)


def _set_recovery_constraints(*, include_recovery: bool) -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_update")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_delete")
    user_actions = _USER_ACTIONS if include_recovery else _USER_ACTIONS_WITHOUT_RECOVERY
    user_pair = f" OR (action IN ({user_actions}) AND object_type = 'user')"

    with op.batch_alter_table(
        "audit_events", recreate="always" if dialect == "sqlite" else "auto"
    ) as batch:
        batch.drop_constraint("ck_audit_events_action", type_="check")
        batch.drop_constraint("ck_audit_events_action_object_pair", type_="check")
        if include_recovery:
            batch.create_check_constraint(
                "ck_audit_events_recovery_actor",
                "(action != 'user.password_recovered') OR "
                "(actor_type = 'SYSTEM' AND actor_user_id IS NULL)",
            )
        else:
            batch.drop_constraint("ck_audit_events_recovery_actor", type_="check")
        batch.create_check_constraint(
            "ck_audit_events_action",
            f"action IN ({_MEETING_ACTIONS}, {_BRIEF_ACTIONS}, "
            f"'disposition.created', {_ACTION_ITEM_ACTIONS}, {user_actions})",
        )
        batch.create_check_constraint(
            "ck_audit_events_action_object_pair",
            f"(action IN ({_MEETING_ACTIONS}) AND object_type = 'meeting') OR "
            f"(action IN ({_BRIEF_ACTIONS}) AND object_type = 'decision_brief_version') OR "
            "(action = 'disposition.created' AND object_type = 'disposition') OR "
            f"(action IN ({_ACTION_ITEM_ACTIONS}) AND object_type = 'action_item')"
            f"{user_pair}",
        )

    if dialect == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_audit_events_no_update
            BEFORE UPDATE ON audit_events
            BEGIN
                SELECT RAISE(ABORT, 'Audit event history is append-only');
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_events_no_delete
            BEFORE DELETE ON audit_events
            BEGIN
                SELECT RAISE(ABORT, 'Audit event history is append-only');
            END
            """
        )


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError("Break-glass audit migration requires PostgreSQL or SQLite")
    _set_recovery_constraints(include_recovery=True)


def downgrade() -> None:
    recovery_events = (
        op.get_bind()
        .execute(
            sa.text("SELECT count(*) FROM audit_events WHERE action = 'user.password_recovered'")
        )
        .scalar_one()
    )
    if recovery_events:
        raise RuntimeError("Cannot downgrade while Super Admin recovery audit events exist")
    _set_recovery_constraints(include_recovery=False)
