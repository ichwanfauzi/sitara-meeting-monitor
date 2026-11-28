import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from app import break_glass_recovery as recovery
from app.core.security import hash_password, hash_session_token, verify_password
from app.db.base import Base
from app.models import meeting as meeting_models
from app.models.audit import AuditEvent
from app.models.auth import Role, User, UserSession
from app.schemas.audit import AuditEventCreate
from app.services.audit import AuditEventWriteError
from pydantic import ValidationError
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def recovery_context() -> Iterator[tuple[sessionmaker[Session], User]]:
    meeting_models.Meeting.__mapper__.registry.configure()
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        role = Role(role_code="SUPER_ADMIN", role_name="Super Admin")
        user = User(
            email="synthetic-admin@example.test",
            full_name="Synthetic Super Admin",
            password_hash=hash_password("synthetic-original-password"),
            is_active=True,
        )
        user.roles.append(role)
        session.add(user)
        session.flush()
        session.add_all(
            [
                UserSession(
                    user_id=user.id,
                    token_hash=hash_session_token("synthetic-session-one"),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
                UserSession(
                    user_id=user.id,
                    token_hash=hash_session_token("synthetic-session-two"),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            ]
        )
        session.commit()
        target = user

    try:
        yield factory, target
    finally:
        engine.dispose()


def test_recovery_requires_testing_environment() -> None:
    for app_env in ("development", "production", "", "TESTING"):
        with pytest.raises(recovery.RecoveryConfigurationError):
            recovery.validate_recovery_environment(app_env)

    recovery.validate_recovery_environment("testing")


@pytest.mark.parametrize(
    "field,value",
    [
        ("database_name", "sitara_utama"),
        ("database_name", "sitara_dev"),
        ("database_name", "sitara_production"),
        ("database_user", "sitara_app"),
        ("server_address", "127.0.0.1"),
        ("server_port", 5433),
        ("server_version", "16.14"),
        ("system_identifier", "1"),
    ],
)
def test_recovery_requires_exact_database_fingerprint(field: str, value: object) -> None:
    identity = replace(recovery.ALLOWED_DATABASE_FINGERPRINT, **{field: value})

    with pytest.raises(recovery.RecoveryConfigurationError):
        recovery.validate_database_fingerprint(identity)


def test_database_fingerprint_reader_uses_select_only_queries() -> None:
    class FakeResult:
        def one(self) -> tuple[str, str, str, int, str]:
            return (
                "sitara-stage44-e7761be7_test",
                "sitara_stage44",
                "192.168.128.2/32",
                5432,
                "16.15",
            )

        def scalar_one(self) -> str:
            return "7712941118774767650"

    class FakeSession:
        statements: list[str] = []

        def execute(self, statement: object) -> FakeResult:
            query = str(statement)
            self.statements.append(query)
            assert query.lstrip().upper().startswith("SELECT")
            return FakeResult()

    session = FakeSession()
    fingerprint = recovery.read_database_fingerprint(cast(Session, session))

    assert fingerprint == recovery.ALLOWED_DATABASE_FINGERPRINT
    assert len(session.statements) == 2


def test_recovery_audit_schema_requires_system_actor_and_safe_metadata() -> None:
    payload = {
        "actor_user_id": None,
        "actor_roles": [],
        "actor_type": "SYSTEM",
        "action": "user.password_recovered",
        "object_type": "user",
        "object_id": uuid4(),
        "result": "SUCCEEDED",
        "before_values": {"must_change_password": "false"},
        "after_values": {"must_change_password": "true", "reason": "Synthetic recovery test"},
    }

    event = AuditEventCreate(**payload)

    assert event.actor_type == "SYSTEM"
    assert event.after_values == {
        "must_change_password": "true",
        "reason": "Synthetic recovery test",
    }
    with pytest.raises(ValidationError):
        AuditEventCreate(**{**payload, "actor_type": "USER", "actor_user_id": uuid4()})
    with pytest.raises(ValidationError):
        AuditEventCreate(
            **{
                **payload,
                "after_values": {
                    "must_change_password": "true",
                    "reason": "Synthetic recovery test",
                    "temporary_password": "must-not-be-audit-data",
                },
            }
        )


def test_recovery_updates_password_revokes_sessions_and_audits_system_actor(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, target = recovery_context

    with factory() as session:
        session.add(
            UserSession(
                user_id=target.id,
                token_hash=hash_session_token("synthetic-already-revoked"),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                revoked_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        session.commit()
        temporary_password = recovery.recover_super_admin_password(
            session,
            target_user_id=target.id,
            reason="Synthetic Stage 4.4 access restoration test",
        )

    with factory() as session:
        refreshed_target = session.get(User, target.id)
        assert refreshed_target is not None
        assert verify_password(temporary_password, refreshed_target.password_hash)
        assert refreshed_target.must_change_password is True
        sessions = list(
            session.scalars(select(UserSession).where(UserSession.user_id == target.id))
        )
        assert len(sessions) == 3
        assert all(item.revoked_at is not None for item in sessions)
        event = session.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "user.password_recovered",
                AuditEvent.object_id == target.id,
            )
        )
        assert event is not None
        assert event.actor_type == "SYSTEM"
        assert event.actor_user_id is None
        assert event.actor_roles == []
        assert event.after_values == {
            "must_change_password": "true",
            "reason": "Synthetic Stage 4.4 access restoration test",
        }
        assert temporary_password not in str(event.after_values)
        assert refreshed_target.password_hash not in str(event.after_values)


@pytest.mark.parametrize("target_kind", ["missing", "inactive", "wrong_role", "mixed_role"])
def test_recovery_rejects_ineligible_targets_without_mutation(
    recovery_context: tuple[sessionmaker[Session], User],
    target_kind: str,
) -> None:
    factory, target = recovery_context
    target_id = target.id
    with factory() as session:
        db_target = session.get(User, target.id)
        assert db_target is not None
        if target_kind == "missing":
            target_id = uuid4()
        elif target_kind == "inactive":
            db_target.is_active = False
        elif target_kind == "wrong_role":
            db_target.roles[:] = [Role(role_code="MANAGER_LEGAL", role_name="Manager Legal")]
        elif target_kind == "mixed_role":
            db_target.roles.append(Role(role_code="MANAGER_LEGAL", role_name="Manager Legal"))
        session.commit()
        original_hash = db_target.password_hash

        with pytest.raises(recovery.RecoveryTargetError):
            session.rollback()
            recovery.recover_super_admin_password(
                session,
                target_user_id=target_id,
                reason="Synthetic invalid target test",
            )

        session.rollback()
        refreshed = session.get(User, target.id)
        assert refreshed is not None
        assert refreshed.password_hash == original_hash
        assert (
            session.scalar(
                select(AuditEvent.id).where(AuditEvent.action == "user.password_recovered")
            )
            is None
        )
        assert all(
            item.revoked_at is None
            for item in session.scalars(select(UserSession).where(UserSession.user_id == target.id))
        )


def test_recovery_requires_a_nonempty_reason(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, target = recovery_context

    with factory() as session, pytest.raises(recovery.RecoveryConfirmationError):
        recovery.recover_super_admin_password(
            session,
            target_user_id=target.id,
            reason="  ",
        )


def test_recovery_cli_cancel_and_empty_reason_do_not_mutate_account(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, target = recovery_context
    common = {
        "app_env": "testing",
        "session_factory": factory,
        "identity_reader": lambda _session: recovery.ALLOWED_DATABASE_FINGERPRINT,
        "output_fn": lambda _message: None,
    }
    for answers in (
        iter([target.email, "", ""]),
        iter([target.email, "Synthetic reason", "CANCEL"]),
    ):
        with pytest.raises(recovery.RecoveryConfirmationError):
            recovery.run_recovery_cli(
                input_fn=lambda _prompt, answers=answers: next(answers), **common
            )

    with factory() as session:
        refreshed = session.get(User, target.id)
        assert refreshed is not None
        assert verify_password("synthetic-original-password", refreshed.password_hash)
        assert refreshed.must_change_password is False
        assert session.scalar(select(AuditEvent.id)) is None
        assert all(
            item.revoked_at is None
            for item in session.scalars(select(UserSession).where(UserSession.user_id == target.id))
        )


def test_recovery_cli_rejects_non_testing_environment_before_database_access(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, _ = recovery_context
    identity_checked = False

    def identity_reader(_session: Session) -> recovery.DatabaseFingerprint:
        nonlocal identity_checked
        identity_checked = True
        return recovery.ALLOWED_DATABASE_FINGERPRINT

    with pytest.raises(recovery.RecoveryConfigurationError):
        recovery.run_recovery_cli(
            app_env="production",
            session_factory=factory,
            identity_reader=identity_reader,
            input_fn=lambda _prompt: "",
            output_fn=lambda _message: None,
        )

    assert identity_checked is False


def test_recovery_rejects_case_insensitive_ambiguous_target(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, target = recovery_context
    with factory() as session:
        role = session.scalar(select(Role).where(Role.role_code == "SUPER_ADMIN"))
        assert role is not None
        duplicate = User(
            email=target.email.upper(),
            full_name="Synthetic Duplicate Super Admin",
            password_hash=hash_password("synthetic-duplicate-password"),
            is_active=True,
            roles=[role],
        )
        session.add(duplicate)
        session.commit()
        with pytest.raises(recovery.RecoveryTargetError, match="ambiguous"):
            recovery.find_active_super_admin(session, target.email)


def test_recovery_cli_displays_password_only_after_commit_and_does_not_write_a_file(
    recovery_context: tuple[sessionmaker[Session], User],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, target = recovery_context
    output: list[str] = []
    answers = iter(
        [
            target.email,
            "Synthetic Stage 4.4 access restoration test",
            f"RECOVER {target.email}",
        ]
    )

    def capture_output(message: str) -> None:
        output.append(message)
        if message.startswith("Temporary password (shown once): "):
            with factory() as check_session:
                assert (
                    check_session.scalar(
                        select(AuditEvent.id).where(
                            AuditEvent.action == "user.password_recovered",
                            AuditEvent.object_id == target.id,
                        )
                    )
                    is not None
                )

    recovery.run_recovery_cli(
        app_env="testing",
        session_factory=factory,
        identity_reader=lambda _session: recovery.ALLOWED_DATABASE_FINGERPRINT,
        input_fn=lambda _prompt: next(answers),
        output_fn=capture_output,
    )

    password_lines = [line for line in output if line.startswith("Temporary password")]
    assert len(password_lines) == 1
    temporary_password = password_lines[0].split(": ", maxsplit=1)[1]
    assert temporary_password not in caplog.text
    with factory() as session:
        refreshed = session.get(User, target.id)
        assert refreshed is not None
        assert verify_password(temporary_password, refreshed.password_hash)
    assert list(tmp_path.iterdir()) == []


def test_recovery_cli_does_not_display_password_when_commit_fails(
    recovery_context: tuple[sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, target = recovery_context
    output: list[str] = []
    answers = iter(
        [
            target.email,
            "Synthetic audit failure test",
            f"RECOVER {target.email}",
        ]
    )

    def fail_audit(*_args: object, **_kwargs: object) -> None:
        raise AuditEventWriteError("synthetic audit failure")

    monkeypatch.setattr(recovery, "append_user_account_event", fail_audit)
    with pytest.raises(recovery.RecoveryPersistenceError):
        recovery.run_recovery_cli(
            app_env="testing",
            session_factory=factory,
            identity_reader=lambda _session: recovery.ALLOWED_DATABASE_FINGERPRINT,
            input_fn=lambda _prompt: next(answers),
            output_fn=output.append,
        )

    assert not any(line.startswith("Temporary password") for line in output)


def test_recovery_cli_rejects_database_mismatch_before_prompting(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, _ = recovery_context
    prompted = False
    identity = replace(recovery.ALLOWED_DATABASE_FINGERPRINT, database_name="sitara_utama")

    def input_fn(_prompt: str) -> str:
        nonlocal prompted
        prompted = True
        return ""

    with pytest.raises(recovery.RecoveryConfigurationError):
        recovery.run_recovery_cli(
            app_env="testing",
            session_factory=factory,
            identity_reader=lambda _session: identity,
            input_fn=input_fn,
            output_fn=lambda _message: None,
        )

    assert prompted is False


def test_recovery_cli_requires_an_interactive_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    standard_out = StringIO()
    standard_error = StringIO()
    monkeypatch.setattr(sys, "stdin", StringIO())
    monkeypatch.setattr(sys, "stdout", standard_out)
    monkeypatch.setattr(sys, "stderr", standard_error)

    assert recovery.main() == 2
    assert "interactive terminal" in standard_error.getvalue()
    assert standard_out.getvalue() == ""


def test_recovery_rolls_back_password_and_sessions_when_audit_fails(
    recovery_context: tuple[sessionmaker[Session], User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, target = recovery_context

    def fail_audit(*_args: object, **_kwargs: object) -> None:
        raise AuditEventWriteError("synthetic audit failure")

    monkeypatch.setattr(recovery, "append_user_account_event", fail_audit)
    with factory() as session, pytest.raises(recovery.RecoveryPersistenceError):
        recovery.recover_super_admin_password(
            session,
            target_user_id=target.id,
            reason="Synthetic rollback test",
        )

    with factory() as session:
        refreshed = session.get(User, target.id)
        assert refreshed is not None
        assert verify_password("synthetic-original-password", refreshed.password_hash)
        assert refreshed.must_change_password is False
        assert all(
            item.revoked_at is None
            for item in session.scalars(select(UserSession).where(UserSession.user_id == target.id))
        )
        assert session.scalar(select(AuditEvent.id)) is None


def test_recovery_rolls_back_session_revocation_when_password_update_fails(
    recovery_context: tuple[sessionmaker[Session], User],
) -> None:
    factory, target = recovery_context
    with factory() as session:
        session.execute(
            text(
                "CREATE TRIGGER reject_recovery_password_update "
                "BEFORE UPDATE OF password_hash ON users "
                "BEGIN SELECT RAISE(ABORT, 'synthetic update failure'); END"
            )
        )
        session.commit()

    with factory() as session, pytest.raises(recovery.RecoveryPersistenceError):
        recovery.recover_super_admin_password(
            session,
            target_user_id=target.id,
            reason="Synthetic update rollback test",
        )

    with factory() as session:
        refreshed = session.get(User, target.id)
        assert refreshed is not None
        assert verify_password("synthetic-original-password", refreshed.password_hash)
        assert refreshed.must_change_password is False
        assert all(
            item.revoked_at is None
            for item in session.scalars(select(UserSession).where(UserSession.user_id == target.id))
        )
        assert session.scalar(select(AuditEvent.id)) is None
