"""One-time, local recovery of an existing Stage 4.4 Super Admin account."""

from __future__ import annotations

import ipaddress
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.core.config import get_settings
from app.core.roles import SUPER_ADMIN_ROLE
from app.core.security import hash_password
from app.db.session import _get_session_factory
from app.models.auth import User, UserSession
from app.services.audit import AuditEventWriteError, append_user_account_event


@dataclass(frozen=True)
class DatabaseFingerprint:
    database_name: str
    database_user: str
    server_address: str
    server_port: int
    server_version: str
    system_identifier: str


ALLOWED_DATABASE_FINGERPRINT = DatabaseFingerprint(
    database_name="sitara-stage44-e7761be7_test",
    database_user="sitara_stage44",
    server_address="192.168.128.2",
    server_port=5432,
    server_version="16.15",
    system_identifier="7712941118774767650",
)


class RecoveryError(RuntimeError):
    """Base error for a refused or failed break-glass recovery."""


class RecoveryConfigurationError(RecoveryError):
    """Raised when the environment or connected database is not allowed."""


class RecoveryTargetError(RecoveryError):
    """Raised when the selected account is not an eligible Super Admin."""


class RecoveryConfirmationError(RecoveryError):
    """Raised when operator confirmation or reason is missing or invalid."""


class RecoveryPersistenceError(RecoveryError):
    """Raised when the account update and audit event cannot be committed."""


def validate_recovery_environment(app_env: str) -> None:
    if app_env != "testing":
        raise RecoveryConfigurationError("Break-glass recovery requires APP_ENV=testing")


def validate_database_fingerprint(fingerprint: DatabaseFingerprint) -> None:
    if fingerprint != ALLOWED_DATABASE_FINGERPRINT:
        raise RecoveryConfigurationError(
            "The connected database is not the allowlisted Stage 4.4 recovery target"
        )


def read_database_fingerprint(session: Session) -> DatabaseFingerprint:
    try:
        row = session.execute(
            text(
                "SELECT current_database(), current_user, inet_server_addr()::text, "
                "inet_server_port(), current_setting('server_version')"
            )
        ).one()
        system_identifier = session.execute(
            text("SELECT system_identifier::text FROM pg_control_system()")
        ).scalar_one()
        address = ipaddress.ip_interface(row[2]).ip.compressed
    except (SQLAlchemyError, TypeError, ValueError) as error:
        raise RecoveryConfigurationError(
            "Could not verify the connected PostgreSQL server fingerprint"
        ) from error

    return DatabaseFingerprint(
        database_name=row[0],
        database_user=row[1],
        server_address=address,
        server_port=row[3],
        server_version=row[4],
        system_identifier=system_identifier,
    )


def find_active_super_admin(session: Session, email: str) -> User:
    normalized_email = email.strip().casefold()
    if not normalized_email:
        raise RecoveryTargetError("An existing Super Admin account must be selected")
    try:
        candidates = list(
            session.scalars(
                select(User)
                .options(selectinload(User.roles))
                .where(func.lower(User.email) == normalized_email)
            )
        )
    except SQLAlchemyError as error:
        raise RecoveryPersistenceError("Could not read the selected account") from error

    if len(candidates) != 1:
        raise RecoveryTargetError("The selected account was not found or is ambiguous")
    user = candidates[0]
    if not user.is_active or {role.role_code for role in user.roles} != {SUPER_ADMIN_ROLE}:
        raise RecoveryTargetError("The selected account must be an active Super Admin")
    return user


def recover_super_admin_password(
    session: Session,
    *,
    target_user_id: UUID,
    reason: str,
) -> str:
    normalized_reason = reason.strip()
    if not normalized_reason or len(normalized_reason) > 500:
        raise RecoveryConfirmationError("A recovery reason of 1 to 500 characters is required")
    if any(ord(character) < 32 for character in normalized_reason):
        raise RecoveryConfirmationError("The recovery reason must not contain control characters")

    temporary_password: str | None = None
    try:
        with session.begin():
            user = session.scalar(
                select(User)
                .options(selectinload(User.roles))
                .where(User.id == target_user_id)
                .with_for_update()
            )
            if (
                user is None
                or not user.is_active
                or {role.role_code for role in user.roles} != {SUPER_ADMIN_ROLE}
            ):
                raise RecoveryTargetError("The selected account must be an active Super Admin")

            prior_must_change_password = user.must_change_password
            temporary_password = secrets.token_urlsafe(32)
            user.password_hash = hash_password(temporary_password)
            user.must_change_password = True
            session.execute(
                update(UserSession)
                .where(
                    UserSession.user_id == user.id,
                    UserSession.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC))
            )
            append_user_account_event(
                session,
                actor=None,
                action="user.password_recovered",
                user_id=user.id,
                before_values={"must_change_password": str(prior_must_change_password).lower()},
                after_values={
                    "must_change_password": "true",
                    "reason": normalized_reason,
                },
            )
            session.flush()
    except RecoveryTargetError:
        raise
    except (SQLAlchemyError, ValidationError, AuditEventWriteError) as error:
        raise RecoveryPersistenceError(
            "Recovery changes and audit event could not be committed"
        ) from error

    if temporary_password is None:
        raise RecoveryPersistenceError("Recovery did not produce a committed password")
    return temporary_password


def run_recovery_cli(
    *,
    app_env: str,
    session_factory: sessionmaker[Session],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    identity_reader: Callable[[Session], DatabaseFingerprint] = read_database_fingerprint,
) -> None:
    validate_recovery_environment(app_env)
    with session_factory() as session:
        fingerprint = identity_reader(session)
    validate_database_fingerprint(fingerprint)

    target_email = input_fn("Existing Super Admin email: ")
    with session_factory() as session:
        user = find_active_super_admin(session, target_email)
        target_id = user.id
        account_name = user.full_name
        account_email = user.email
        session.rollback()

    output_fn("Break-glass recovery target")
    output_fn(f"APP_ENV: {app_env}")
    output_fn(f"Database: {fingerprint.database_name}")
    output_fn(f"Database role: {fingerprint.database_user}")
    output_fn(f"PostgreSQL: {fingerprint.server_version}")
    output_fn(f"Server: {fingerprint.server_address}:{fingerprint.server_port}")
    output_fn(f"System identifier: {fingerprint.system_identifier}")
    output_fn(f"Account: {account_name} <{account_email}> ({target_id}) [{SUPER_ADMIN_ROLE}]")

    reason = input_fn("Reason for recovery (non-secret, required): ")
    if not reason.strip() or len(reason.strip()) > 500:
        raise RecoveryConfirmationError("A recovery reason of 1 to 500 characters is required")
    confirmation = input_fn(f"Type RECOVER {account_email} to continue: ")
    if confirmation != f"RECOVER {account_email}":
        raise RecoveryConfirmationError("Recovery confirmation did not match; no changes made")

    with session_factory() as session:
        temporary_password = recover_super_admin_password(
            session,
            target_user_id=target_id,
            reason=reason,
        )

    output_fn("Recovery committed. Existing sessions were revoked; password change is required.")
    output_fn(f"Temporary password (shown once): {temporary_password}")


def main() -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Break-glass recovery requires a local interactive terminal.", file=sys.stderr)
        return 2

    settings = get_settings()
    try:
        validate_recovery_environment(settings.app_env)
        if not settings.database_url:
            raise RecoveryConfigurationError("The application database is not configured")
        run_recovery_cli(
            app_env=settings.app_env,
            session_factory=_get_session_factory(settings.database_url),
        )
    except (RecoveryError, SQLAlchemyError, EOFError, KeyboardInterrupt) as error:
        message = str(error) if isinstance(error, RecoveryError) else "Recovery was interrupted"
        print(f"Break-glass recovery failed: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
