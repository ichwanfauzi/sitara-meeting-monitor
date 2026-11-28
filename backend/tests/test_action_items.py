import hashlib
import os
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from app import evidence_scanner_worker as evidence_worker
from app.core.config import get_settings
from app.core.security import hash_password
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.action_item import (
    ActionItem,
    ActionItemAssignment,
    ActionItemEvidence,
    ActionItemEvidenceScan,
    ActionItemStatus,
    ActionItemStatusHistory,
    CompletionVerification,
    ProgressUpdate,
)
from app.models.audit import AuditEvent
from app.models.auth import Role, User
from app.models.disposition import Disposition, DispositionTarget
from app.models.meeting import (
    Meeting,
    MeetingParticipant,
    MeetingStatus,
    MinutesDecision,
    MinutesDiscussion,
    MinutesRevision,
)
from app.models.notification import Notification
from app.models.organization import OrganizationUnit, ReportingLine, UserUnitMembership
from app.schemas.action_items import ActionItemStatusChange
from app.schemas.audit import AuditEventCreate
from app.services.action_items import change_action_item_status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


@pytest.fixture
def action_item_context() -> Iterator[tuple[Session, dict[str, User], dict[str, UUID]]]:
    daemon_e2e = os.environ.get("SITARA_CLAMAV_DAEMON_E2E") == "1"
    if daemon_e2e:
        database_url = os.environ.get("SITARA_CLAMAV_E2E_DATABASE_URL")
        if not database_url:
            pytest.fail("Disposable ClamAV E2E database URL is required", pytrace=False)
        try:
            database_target = make_url(database_url)
        except Exception:
            pytest.fail("Disposable ClamAV E2E database URL is invalid", pytrace=False)
        if (
            database_target.database != "sitara_clamav_e2e"
            or database_target.username != "sitara_e2e"
            or database_target.host != "sitara-clamav-e2e-postgres"
        ):
            pytest.fail(
                "Refusing a ClamAV E2E database outside the disposable target", pytrace=False
            )
        engine = create_engine(database_url, pool_pre_ping=True)
        with engine.connect() as connection:
            current_database = connection.scalar(text("SELECT current_database()"))
            current_user = connection.scalar(text("SELECT current_user"))
            migration_head = connection.scalar(text("SELECT version_num FROM alembic_version"))
        if (
            current_database != "sitara_clamav_e2e"
            or current_user != "sitara_e2e"
            or migration_head != "0033_break_glass_recovery"
        ):
            engine.dispose()
            pytest.fail(
                "Disposable ClamAV E2E database identity or migration head is invalid",
                pytrace=False,
            )
    else:
        engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        event.listen(
            engine,
            "connect",
            lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
        )
        Base.metadata.create_all(engine)
    session = Session(engine, expire_on_commit=False)

    role_codes = {"SEKRETARIAT", "MANAGER_LEGAL", "REKTOR", "WAREK", "PIC", "SUPER_ADMIN"}
    roles = {
        role.role_code: role
        for role in session.scalars(select(Role).where(Role.role_code.in_(role_codes)))
    }
    missing_roles = role_codes - roles.keys()
    for code in missing_roles:
        roles[code] = Role(role_code=code, role_name=code)
    session.add_all(roles[code] for code in missing_roles)
    users: dict[str, User] = {}
    role_assignments = {
        "secretariat": ("SEKRETARIAT",),
        "manager_legal": ("MANAGER_LEGAL",),
        "mixed_manager_pic": ("MANAGER_LEGAL", "PIC"),
        "pic_main": ("WAREK", "PIC"),
        "pic_support": ("WAREK", "PIC"),
        "pic_unassigned": ("PIC",),
        "pic_no_membership": ("WAREK",),
        "rector": ("REKTOR",),
        "warek": ("WAREK",),
        "other_rector": ("REKTOR",),
        "mixed_rector_pic": ("REKTOR", "PIC"),
        "secretariat_leader": ("SEKRETARIAT", "WAREK"),
        "super_admin": ("SUPER_ADMIN",),
        "mixed_admin_secretariat": ("SUPER_ADMIN", "SEKRETARIAT"),
    }
    for name, user_roles in role_assignments.items():
        user = User(
            email=f"{name}@example.test",
            full_name=name.replace("_", " ").title(),
            job_title="Wakil Rektor I" if name == "pic_main" else None,
            password_hash=hash_password("synthetic-password"),
            is_active=name != "pic_unassigned",
        )
        user.roles.extend(roles[code] for code in user_roles)
        users[name] = user
    session.add_all(users.values())

    unit = OrganizationUnit(unit_code="TEST-UNIT", name="Synthetic Test Unit")
    session.add(unit)
    session.flush()
    now = datetime.now(UTC)
    members = (
        "secretariat",
        "manager_legal",
        "mixed_manager_pic",
        "pic_main",
        "pic_support",
        "pic_unassigned",
        "rector",
        "warek",
        "other_rector",
        "mixed_rector_pic",
        "secretariat_leader",
    )
    for name in members:
        session.add(
            UserUnitMembership(
                user_id=users[name].id,
                unit_id=unit.id,
                valid_from=now.replace(year=now.year - 1),
            )
        )
    session.add_all(
        [
            ReportingLine(
                manager_user_id=users["rector"].id,
                subordinate_user_id=users["pic_main"].id,
                valid_from=now.replace(year=now.year - 1),
            ),
            ReportingLine(
                manager_user_id=users["rector"].id,
                subordinate_user_id=users["pic_support"].id,
                valid_from=now.replace(year=now.year - 1),
            ),
            ReportingLine(
                manager_user_id=users["warek"].id,
                subordinate_user_id=users["pic_main"].id,
                valid_from=now.replace(year=now.year - 1),
            ),
            ReportingLine(
                manager_user_id=users["warek"].id,
                subordinate_user_id=users["pic_support"].id,
                valid_from=now.replace(year=now.year - 1),
            ),
        ]
    )

    meeting_id, revision_id = uuid4(), uuid4()
    discussion_id, decision_id = uuid4(), uuid4()
    non_action_decision_id, other_meeting_id = uuid4(), uuid4()
    other_revision_id, other_discussion_id, other_decision_id = uuid4(), uuid4(), uuid4()
    session.add_all(
        [
            Meeting(
                id=meeting_id,
                meeting_number="TEST-RAPIM-001",
                title="Synthetic action item meeting",
                meeting_date=date(2026, 10, 21),
                created_by_id=users["secretariat"].id,
                status=MeetingStatus.LIVE,
                notetaker_id=users["secretariat"].id,
            ),
            Meeting(
                id=other_meeting_id,
                meeting_number="TEST-RAPIM-002",
                title="Other synthetic meeting",
                meeting_date=date(2026, 10, 21),
                created_by_id=users["secretariat"].id,
                status=MeetingStatus.LIVE,
                notetaker_id=users["secretariat"].id,
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            MeetingParticipant(meeting_id=meeting_id, user_id=users["rector"].id),
            MeetingParticipant(meeting_id=meeting_id, user_id=users["warek"].id),
            MeetingParticipant(meeting_id=meeting_id, user_id=users["mixed_rector_pic"].id),
        ]
    )
    session.add_all(
        [
            MinutesRevision(
                id=revision_id,
                meeting_id=meeting_id,
                revision_number=1,
                format_version=2,
                content=None,
                created_by_id=users["secretariat"].id,
            ),
            MinutesRevision(
                id=other_revision_id,
                meeting_id=other_meeting_id,
                revision_number=1,
                format_version=2,
                content=None,
                created_by_id=users["secretariat"].id,
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            MinutesDiscussion(
                id=discussion_id,
                meeting_id=meeting_id,
                minutes_revision_id=revision_id,
                agenda_id=_create_agenda(session, meeting_id),
                discussion_number=1,
                content="Synthetic discussion",
            ),
            MinutesDiscussion(
                id=other_discussion_id,
                meeting_id=other_meeting_id,
                minutes_revision_id=other_revision_id,
                agenda_id=_create_agenda(session, other_meeting_id),
                discussion_number=1,
                content="Other synthetic discussion",
            ),
        ]
    )
    session.flush()
    session.add_all(
        [
            MinutesDecision(
                id=decision_id,
                meeting_id=meeting_id,
                minutes_revision_id=revision_id,
                discussion_id=discussion_id,
                decision_number=1,
                decision_text="Complete the synthetic task",
                output_expected="Synthetic output",
                is_action_item=True,
            ),
            MinutesDecision(
                id=non_action_decision_id,
                meeting_id=meeting_id,
                minutes_revision_id=revision_id,
                discussion_id=discussion_id,
                decision_number=2,
                decision_text="Record only, no follow-up",
                is_action_item=False,
            ),
            MinutesDecision(
                id=other_decision_id,
                meeting_id=other_meeting_id,
                minutes_revision_id=other_revision_id,
                discussion_id=other_discussion_id,
                decision_number=1,
                decision_text="Other task source",
                is_action_item=True,
            ),
        ]
    )
    session.commit()
    app.dependency_overrides[get_db] = lambda: session
    refs = {
        "meeting_id": meeting_id,
        "revision_id": revision_id,
        "decision_id": decision_id,
        "non_action_decision_id": non_action_decision_id,
        "other_meeting_id": other_meeting_id,
        "other_revision_id": other_revision_id,
        "other_decision_id": other_decision_id,
        "unit_id": unit.id,
    }
    try:
        yield session, users, refs
    finally:
        app.dependency_overrides.clear()
        session.close()
        engine.dispose()


def _create_agenda(session: Session, meeting_id: UUID, number: int = 1) -> UUID:
    from app.models.meeting import Agenda

    agenda = Agenda(meeting_id=meeting_id, agenda_number=number, title="Synthetic agenda")
    session.add(agenda)
    session.flush()
    return agenda.id


def _login(client: TestClient, user: User) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": user.email, "password": "synthetic-password"},
    )
    assert response.status_code == 200
    csrf_token = client.cookies.get("sitara_csrf")
    assert csrf_token
    client.headers.update({"X-CSRF-Token": csrf_token})


def _task_payload(refs: dict[str, UUID], **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "meeting_id": str(refs["meeting_id"]),
        "source_minutes_revision_id": str(refs["revision_id"]),
        "source_decision_id": str(refs["decision_id"]),
        "responsible_unit_id": str(refs["unit_id"]),
        "title": "Synthetic action item",
        "description": "Complete the agreed task",
        "output_expected": "Reviewed deliverable",
        "due_date": "2026-11-30",
        "priority": "Penting",
        "main_pic_user_id": None,
        "main_pic_origin_unit_id": str(refs["unit_id"]),
    }
    payload.update(overrides)
    return payload


def _disposition_payload(
    session: Session,
    users: dict[str, User],
    refs: dict[str, UUID],
) -> dict[str, object]:
    unit_id = session.scalar(select(OrganizationUnit.id))
    assert unit_id is not None
    pic_role_id = next(role.id for role in users["pic_support"].roles if role.role_code == "PIC")
    return {
        "source_minutes_revision_id": str(refs["revision_id"]),
        "source_decision_id": str(refs["decision_id"]),
        "instruction": "Koordinasikan tindak lanjut lintas unit.",
        "targets": [
            {"target_type": "USER", "user_id": str(users["pic_support"].id)},
            {"target_type": "UNIT", "unit_id": str(unit_id)},
            {"target_type": "ROLE", "role_id": str(pic_role_id)},
        ],
    }


def _create_task(client: TestClient, refs: dict[str, UUID], pic: User) -> dict[str, str]:
    response = client.post(
        "/api/v1/action-items",
        json=_task_payload(refs, main_pic_user_id=str(pic.id)),
    )
    assert response.status_code == 201, response.text
    payload: object = response.json()
    identifier = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(identifier, str):
        pytest.fail("Action Item response has no string id", pytrace=False)
    return {"id": identifier}


def test_secretariat_can_create_multiple_tasks_from_one_actionable_decision(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _task_payload(refs, main_pic_user_id=str(users["pic_main"].id))

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        first = client.post("/api/v1/action-items", json=payload)
        second_payload = {**payload, "title": "Second task from the same decision"}
        second = client.post("/api/v1/action-items", json=second_payload)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["source_decision_id"] == second.json()["source_decision_id"]
    assert first.json()["official_status"] == "BELUM_DIMULAI"
    assert session.query(ActionItem).count() == 2
    assert session.query(ActionItemAssignment).count() == 2


def test_action_item_creation_records_responsible_and_pic_origin_units(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    unit = session.get(OrganizationUnit, refs["unit_id"])
    assert unit is not None
    payload = _task_payload(
        refs,
        main_pic_user_id=str(users["pic_main"].id),
        main_pic_origin_unit_id=str(unit.id),
        responsible_unit_id=str(unit.id),
    )

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 201, response.text
    created = response.json()
    assert created["responsible_unit"] == {
        "id": str(unit.id),
        "unit_code": unit.unit_code,
        "name": unit.name,
    }
    assert created["active_assignments"][0]["pic_origin_unit"] == {
        "id": str(unit.id),
        "unit_code": unit.unit_code,
        "name": unit.name,
    }
    assert created["active_assignments"][0]["assignee_name"] == users["pic_main"].full_name
    assert created["active_assignments"][0]["assignee_job_title"] == "Wakil Rektor I"
    persisted_item = session.get(ActionItem, UUID(created["id"]))
    assert persisted_item is not None
    assert persisted_item.responsible_unit_id == unit.id
    assert persisted_item.assignments[0].pic_origin_unit_id == unit.id


def test_action_item_creation_does_not_require_a_responsible_unit(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _task_payload(refs, main_pic_user_id=str(users["pic_main"].id))
    payload.pop("responsible_unit_id")

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 201, response.text
    created = response.json()
    assert created["responsible_unit"] is None
    persisted_item = session.get(ActionItem, UUID(created["id"]))
    assert persisted_item is not None
    assert persisted_item.responsible_unit_id is None


def test_action_item_creation_allows_active_core_pic_without_membership_or_origin_unit(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _task_payload(
        refs,
        main_pic_user_id=str(users["pic_no_membership"].id),
        main_pic_origin_unit_id=None,
    )

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 201, response.text
    assignment = response.json()["active_assignments"][0]
    assert assignment["assignee_user_id"] == str(users["pic_no_membership"].id)
    assert assignment["pic_origin_unit"] is None
    persisted_assignment = session.get(ActionItemAssignment, UUID(assignment["id"]))
    assert persisted_assignment is not None
    assert persisted_assignment.pic_origin_unit_id is None


def test_action_item_creation_rejects_units_not_active_for_their_purpose(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    task_count = session.query(ActionItem).count()
    base_payload = _task_payload(refs, main_pic_user_id=str(users["pic_main"].id))

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        invalid_origin = client.post(
            "/api/v1/action-items",
            json={**base_payload, "main_pic_origin_unit_id": str(uuid4())},
        )
        invalid_responsible = client.post(
            "/api/v1/action-items",
            json={**base_payload, "responsible_unit_id": str(uuid4())},
        )

    assert invalid_origin.status_code == 422
    assert invalid_responsible.status_code == 422
    assert session.query(ActionItem).count() == task_count


def test_action_item_creation_rejects_non_actionable_and_cross_meeting_sources(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        non_action = client.post(
            "/api/v1/action-items",
            json=_task_payload(
                refs,
                source_decision_id=str(refs["non_action_decision_id"]),
                main_pic_user_id=str(users["pic_main"].id),
            ),
        )
        cross_meeting = client.post(
            "/api/v1/action-items",
            json=_task_payload(
                refs,
                source_decision_id=str(refs["other_decision_id"]),
                main_pic_user_id=str(users["pic_main"].id),
            ),
        )

    assert non_action.status_code == 422
    assert cross_meeting.status_code == 422


def test_action_item_creation_rejects_decision_from_another_revision_of_same_meeting(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    other_revision = MinutesRevision(
        meeting_id=refs["meeting_id"],
        revision_number=2,
        format_version=2,
        content=None,
        created_by_id=users["secretariat"].id,
    )
    session.add(other_revision)
    session.flush()
    discussion = MinutesDiscussion(
        meeting_id=refs["meeting_id"],
        minutes_revision_id=other_revision.id,
        agenda_id=_create_agenda(session, refs["meeting_id"], number=2),
        discussion_number=1,
        content="Different revision discussion",
    )
    session.add(discussion)
    session.flush()
    decision = MinutesDecision(
        meeting_id=refs["meeting_id"],
        minutes_revision_id=other_revision.id,
        discussion_id=discussion.id,
        decision_number=1,
        decision_text="Decision from another revision",
        is_action_item=True,
    )
    session.add(decision)
    session.commit()

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post(
            "/api/v1/action-items",
            json=_task_payload(
                refs,
                source_decision_id=str(decision.id),
                main_pic_user_id=str(users["pic_main"].id),
            ),
        )

    assert response.status_code == 422


@pytest.mark.parametrize("operator_name", ["secretariat", "manager_legal"])
def test_operational_managers_may_select_any_official_status_and_each_change_is_audited(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    operator_name: str,
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users[operator_name])
        created = _create_task(client, refs, users["pic_main"])
        blocked = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "TERKENDALA", "note": "Menunggu data"},
        )
        reset = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 2, "to_status": "BELUM_DIMULAI"},
        )

    assert blocked.status_code == 200, blocked.text
    assert reset.status_code == 200, reset.text
    history = (
        session.query(ActionItemStatusHistory)
        .filter_by(action_item_id=UUID(created["id"]))
        .order_by(ActionItemStatusHistory.event_number)
        .all()
    )
    assert [row.new_status for row in history] == ["BELUM_DIMULAI", "TERKENDALA", "BELUM_DIMULAI"]
    audit_events = (
        session.query(AuditEvent)
        .filter_by(action="action_item.status_changed", object_id=UUID(created["id"]))
        .all()
    )
    assert len(audit_events) == 2
    assert {
        (event.before_values["official_status"], event.after_values["official_status"])
        for event in audit_events
    } == {
        ("BELUM_DIMULAI", "TERKENDALA"),
        ("TERKENDALA", "BELUM_DIMULAI"),
    }
    assert all(
        event.actor_roles == [users[operator_name].roles[0].role_code] for event in audit_events
    )
    assert all(event.correlation_id is not None for event in audit_events)


def test_status_change_notifies_only_active_assignees_with_private_task_target(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    item = ActionItem(
        meeting_id=refs["meeting_id"],
        source_minutes_revision_id=refs["revision_id"],
        source_decision_id=refs["decision_id"],
        title="Synthetic notification task",
        description="Synthetic task description",
        priority="Penting",
        created_by_id=users["secretariat"].id,
    )
    session.add(item)
    session.flush()
    session.add(
        ActionItemAssignment(
            action_item_id=item.id,
            assignee_user_id=users["pic_main"].id,
            assigned_by_user_id=users["secretariat"].id,
            assignment_role="MAIN",
        )
    )
    session.commit()
    change_action_item_status(
        session,
        users["secretariat"],
        item.id,
        ActionItemStatusChange(expected_version=1, to_status=ActionItemStatus.TERKENDALA),
    )
    created_id = str(item.id)

    with TestClient(app) as assigned_client:
        _login(assigned_client, users["pic_main"])
        notifications = assigned_client.get("/api/v1/notifications")
    assert notifications.status_code == 200, notifications.text
    payload = notifications.json()
    assert payload["unread_count"] == 1
    assert len(payload["items"]) == 1
    notification = payload["items"][0]
    assert notification["notification_type"] == "ACTION_ITEM_STATUS_CHANGED"
    assert notification["target_type"] == "ACTION_ITEM"
    assert notification["target_id"] == created_id
    assert item.title not in notification["message"]
    assert str(refs["meeting_id"]) not in notification["message"]

    with TestClient(app) as unrelated_client:
        _login(unrelated_client, users["pic_support"])
        unrelated_notifications = unrelated_client.get("/api/v1/notifications")
    assert unrelated_notifications.status_code == 200
    assert unrelated_notifications.json() == {"items": [], "unread_count": 0}
    denied_read = unrelated_client.post(f"/api/v1/notifications/{notification['id']}/read")
    assert denied_read.status_code == 404

    with TestClient(app) as assigned_client:
        _login(assigned_client, users["pic_main"])
        marked_read = assigned_client.post(f"/api/v1/notifications/{notification['id']}/read")
    assert marked_read.status_code == 200, marked_read.text
    assert marked_read.json()["read_at"] is not None


@pytest.mark.parametrize("operator_name", ["secretariat", "manager_legal"])
def test_completion_request_must_be_reviewed_by_operational_manager_and_preserves_status(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    operator_name: str,
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users[operator_name])
        created = _create_task(client, refs, users["warek"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["warek"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Mohon diperiksa", "completion_requested": True},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users[operator_name])
        review = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": report.json()["id"],
                "outcome": "NEEDS_REVISION",
                "review_note": "Mohon lengkapi output",
            },
        )

    assert report.status_code == 201
    assert review.status_code == 200, review.text
    assert review.json()["official_status"] == "BELUM_DIMULAI"
    assert review.json()["status_history"][-1]["new_status"] == "BELUM_DIMULAI"
    assert review.json()["completion_verifications"][-1]["outcome"] == "NEEDS_REVISION"


def test_create_rolls_back_task_assignment_and_initial_status_on_database_failure(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas.action_items import ActionItemCreate
    from app.services.action_items import ActionItemPersistenceError, create_action_item

    session, users, refs = action_item_context
    payload = ActionItemCreate.model_validate(
        _task_payload(refs, main_pic_user_id=str(users["pic_main"].id))
    )

    def fail_commit() -> None:
        raise SQLAlchemyError("synthetic commit failure")

    monkeypatch.setattr(session, "commit", fail_commit)
    with pytest.raises(ActionItemPersistenceError):
        create_action_item(session, users["secretariat"], payload)

    assert session.query(ActionItem).count() == 0
    assert session.query(ActionItemAssignment).count() == 0
    assert session.query(ActionItemStatusHistory).count() == 0


@pytest.mark.parametrize(
    "user_name",
    [
        "pic_main",
        "super_admin",
        "mixed_admin_secretariat",
        "other_rector",
        "mixed_rector_pic",
    ],
)
def test_only_meeting_leaders_and_secretariat_can_create_action_items(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]], user_name: str
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users[user_name])
        response = client.post(
            "/api/v1/action-items",
            json=_task_payload(refs, main_pic_user_id=str(users["pic_main"].id)),
        )

    assert response.status_code == 403


@pytest.mark.parametrize("user_name", ["secretariat", "manager_legal", "rector", "warek"])
def test_only_operational_managers_can_create_action_items(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]], user_name: str
) -> None:
    session, users, refs = action_item_context
    cross_unit = OrganizationUnit(unit_code="CROSS-UNIT", name="Synthetic Cross Unit")
    session.add(cross_unit)
    session.flush()
    session.add(
        UserUnitMembership(
            user_id=users["mixed_rector_pic"].id,
            unit_id=cross_unit.id,
            valid_from=datetime.now(UTC).replace(year=datetime.now(UTC).year - 1),
        )
    )
    session.commit()
    with TestClient(app) as client:
        _login(client, users[user_name])
        response = client.post(
            "/api/v1/action-items",
            json=_task_payload(refs, main_pic_user_id=str(users["mixed_rector_pic"].id)),
        )

    if user_name in {"secretariat", "manager_legal"}:
        assert response.status_code == 201
        assert response.json()["created_by_id"] == str(users[user_name].id)
        assert response.json()["active_assignments"][0]["assignee_user_id"] == str(
            users["mixed_rector_pic"].id
        )
    else:
        assert response.status_code == 403


def test_secretariat_can_issue_disposition_to_multiple_target_types(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _disposition_payload(session, users, refs)

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert response.status_code == 201, response.text
    result = response.json()
    assert result["meeting_id"] == str(refs["meeting_id"])
    assert result["source_minutes_revision_id"] == str(refs["revision_id"])
    assert result["source_decision_id"] == str(refs["decision_id"])
    assert result["issued_by_user_id"] == str(users["secretariat"].id)
    assert result["instruction"] == payload["instruction"]
    assert {target["target_type"] for target in result["targets"]} == {"USER", "UNIT", "ROLE"}
    audit_event = session.scalar(
        select(AuditEvent).where(
            AuditEvent.object_id == UUID(result["id"]),
            AuditEvent.action == "disposition.created",
        )
    )
    assert audit_event is not None
    assert audit_event.actor_user_id == users["secretariat"].id
    assert audit_event.correlation_id is not None
    assert str(audit_event.correlation_id) == response.headers["X-Correlation-ID"]
    assert audit_event.after_values == {
        "source_minutes_revision_id": str(refs["revision_id"]),
        "source_decision_id": str(refs["decision_id"]),
        "target_count": "3",
        "target_types": "ROLE,UNIT,USER",
    }
    assert "Koordinasikan tindak lanjut lintas unit." not in str(audit_event.after_values)
    assert (
        session.query(DispositionTarget).filter_by(disposition_id=UUID(result["id"])).count() == 3
    )


def test_disposition_read_and_target_directory_require_authorized_meeting_officials(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=_disposition_payload(session, users, refs),
        )
        assert created.status_code == 201, created.text

        dispositions = client.get(f"/api/v1/meetings/{refs['meeting_id']}/dispositions")
        directory = client.get(
            f"/api/v1/meetings/{refs['meeting_id']}/disposition-targets?query=PIC"
        )

        assert dispositions.status_code == 200, dispositions.text
        assert len(dispositions.json()) == 1
        assert dispositions.json()[0]["id"] == created.json()["id"]
        assert directory.status_code == 200, directory.text
        directory_payload = directory.json()
        assert directory_payload["query"] == "PIC"
        assert users["pic_main"].full_name in {
            entry["full_name"] for entry in directory_payload["users"]
        }
        assert users["pic_unassigned"].full_name not in {
            entry["full_name"] for entry in directory_payload["users"]
        }
        assert directory_payload["units"] == []
        assert {role["role_code"] for role in directory_payload["roles"]} >= {
            "PIC",
        }
        assert "email" not in str(directory_payload)
        assert "password_hash" not in str(directory_payload)
        unit_directory = client.get(
            f"/api/v1/meetings/{refs['meeting_id']}/disposition-targets?query=TEST"
        )
        assert unit_directory.status_code == 200
        assert any(unit["unit_code"] == "TEST-UNIT" for unit in unit_directory.json()["units"])
        assert (
            client.get(
                f"/api/v1/meetings/{refs['meeting_id']}/disposition-targets?query=%20%20"
            ).status_code
            == 422
        )

        for official in ("rector", "warek"):
            _login(client, users[official])
            assert (
                client.get(f"/api/v1/meetings/{refs['meeting_id']}/dispositions").status_code == 200
            )
            assert (
                client.get(
                    f"/api/v1/meetings/{refs['meeting_id']}/disposition-targets?query=PIC"
                ).status_code
                == 200
            )

        _login(client, users["pic_main"])
        denied_list = client.get(f"/api/v1/meetings/{refs['meeting_id']}/dispositions")
        denied_directory = client.get(
            f"/api/v1/meetings/{refs['meeting_id']}/disposition-targets?query=PIC"
        )
        assert denied_list.status_code == 403
        assert denied_directory.status_code == 403

        _login(client, users["other_rector"])
        assert client.get(f"/api/v1/meetings/{refs['meeting_id']}/dispositions").status_code == 403

        _login(client, users["mixed_admin_secretariat"])
        assert client.get(f"/api/v1/meetings/{refs['meeting_id']}/dispositions").status_code == 403


def test_action_item_pic_directory_returns_only_assignable_users_in_meeting_scope(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    roles = {
        role.role_code: role
        for role in session.scalars(select(Role).where(Role.role_code.in_(("PIC", "SUPER_ADMIN"))))
    }
    unit = session.scalar(select(OrganizationUnit))
    assert unit is not None
    cross_unit = OrganizationUnit(unit_code="CROSS-UNIT", name="Synthetic Cross Unit")
    session.add(cross_unit)
    session.flush()
    session.add(
        UserUnitMembership(
            user_id=users["mixed_rector_pic"].id,
            unit_id=cross_unit.id,
            valid_from=datetime.now(UTC).replace(year=datetime.now(UTC).year - 1),
        )
    )
    privileged_pic = User(
        email="privileged-pic@example.test",
        full_name="PIC Privileged",
        password_hash=hash_password("synthetic-password"),
        is_active=True,
        roles=[roles["PIC"], roles["SUPER_ADMIN"]],
    )
    session.add(privileged_pic)
    session.flush()
    session.add(
        UserUnitMembership(
            user_id=privileged_pic.id,
            unit_id=unit.id,
            valid_from=datetime.now(UTC).replace(year=datetime.now(UTC).year - 1),
        )
    )
    session.commit()

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        directory = client.get(
            f"/api/v1/action-items/pic-directory?meeting_id={refs['meeting_id']}&query=PIC"
        )
        short_query = client.get(
            f"/api/v1/action-items/pic-directory?meeting_id={refs['meeting_id']}&query=%20%20"
        )
        missing_meeting = client.get(
            f"/api/v1/action-items/pic-directory?meeting_id={uuid4()}&query=PIC"
        )

        assert directory.status_code == 200, directory.text
        payload = directory.json()
        assert payload["query"] == "PIC"
        assert {entry["full_name"] for entry in payload["pics"]} == {
            users["pic_main"].full_name,
            users["pic_support"].full_name,
            users["mixed_rector_pic"].full_name,
            users["mixed_manager_pic"].full_name,
            users["pic_no_membership"].full_name,
        }
        unit = session.get(OrganizationUnit, refs["unit_id"])
        assert unit is not None
        expected_unit = {"id": str(unit.id), "unit_code": unit.unit_code, "name": unit.name}
        assert expected_unit in payload["units"]
        main_pic_entry = next(
            entry for entry in payload["pics"] if entry["id"] == str(users["pic_main"].id)
        )
        assert main_pic_entry["active_units"] == [expected_unit]
        no_membership_pic_entry = next(
            entry for entry in payload["pics"] if entry["id"] == str(users["pic_no_membership"].id)
        )
        assert no_membership_pic_entry["active_units"] == []
        multi_membership_pic_entry = next(
            entry for entry in payload["pics"] if entry["id"] == str(users["mixed_rector_pic"].id)
        )
        assert {entry["id"] for entry in multi_membership_pic_entry["active_units"]} == {
            expected_unit["id"],
            str(cross_unit.id),
        }
        assert payload["more_pics"] is False
        assert "email" not in str(payload)
        assert "password_hash" not in str(payload)
        assert short_query.status_code == 422
        assert missing_meeting.status_code == 404

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        leader_directory = client.get(
            f"/api/v1/action-items/pic-directory?meeting_id={refs['meeting_id']}&query=PIC"
        )
        assert leader_directory.status_code == 403

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        assert (
            client.get(
                f"/api/v1/action-items/pic-directory?meeting_id={refs['meeting_id']}&query=PIC"
            ).status_code
            == 403
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["other_rector"])
        assert (
            client.get(
                f"/api/v1/action-items/pic-directory?meeting_id={refs['meeting_id']}&query=PIC"
            ).status_code
            == 403
        )


def test_action_item_created_from_disposition_keeps_source_link_and_audit_event(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        disposition_response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json={
                "source_minutes_revision_id": str(refs["revision_id"]),
                "source_decision_id": str(refs["decision_id"]),
                "instruction": "Tindak lanjuti keputusan ini.",
                "targets": [{"target_type": "USER", "user_id": str(users["pic_main"].id)}],
            },
        )
        assert disposition_response.status_code == 201
        disposition_id = disposition_response.json()["id"]

        payload = _task_payload(
            refs,
            main_pic_user_id=str(users["pic_main"].id),
            disposition_id=disposition_id,
        )
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 201, response.text
    result = response.json()
    assert result["disposition_id"] == disposition_id
    action_item = session.get(ActionItem, UUID(result["id"]))
    assert action_item is not None
    assert action_item.disposition_id == UUID(disposition_id)
    audit_event = session.scalar(
        select(AuditEvent).where(
            AuditEvent.object_id == action_item.id,
            AuditEvent.action == "action_item.created",
        )
    )
    assert audit_event is not None
    assert audit_event.actor_user_id == users["secretariat"].id
    assert str(audit_event.correlation_id) == response.headers["X-Correlation-ID"]
    assert audit_event.after_values == {
        "source_minutes_revision_id": str(refs["revision_id"]),
        "source_decision_id": str(refs["decision_id"]),
        "disposition_id": disposition_id,
    }
    assert str(payload["description"]) not in str(audit_event.after_values)
    assert str(users["pic_main"].id) not in str(audit_event.after_values)


def test_action_item_disposition_link_must_match_exact_source(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        disposition_response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json={
                "source_minutes_revision_id": str(refs["revision_id"]),
                "source_decision_id": str(refs["decision_id"]),
                "instruction": "Tindak lanjuti keputusan ini.",
                "targets": [{"target_type": "USER", "user_id": str(users["pic_main"].id)}],
            },
        )
        assert disposition_response.status_code == 201
        payload = _task_payload(
            refs,
            meeting_id=str(refs["other_meeting_id"]),
            source_minutes_revision_id=str(refs["other_revision_id"]),
            source_decision_id=str(refs["other_decision_id"]),
            main_pic_user_id=str(users["pic_main"].id),
            disposition_id=disposition_response.json()["id"],
        )
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "Source must be an actionable decision from the specified meeting revision"
    )
    session.add(
        ActionItem(
            disposition_id=UUID(disposition_response.json()["id"]),
            meeting_id=refs["other_meeting_id"],
            source_minutes_revision_id=refs["other_revision_id"],
            source_decision_id=refs["other_decision_id"],
            title="Synthetic cross-source task",
            description="Must be rejected by the source binding constraint",
            priority="Normal",
            created_by_id=users["secretariat"].id,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()
    assert session.query(ActionItem).count() == 0
    assert session.query(AuditEvent).filter_by(action="action_item.created").count() == 0


def test_action_item_audit_failure_rolls_back_task_assignment_and_history(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import action_items as action_item_service

    session, users, refs = action_item_context
    payload = _task_payload(refs, main_pic_user_id=str(users["pic_main"].id))

    def fail_audit(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("synthetic audit write failure")

    monkeypatch.setattr(
        action_item_service,
        "append_action_item_created_event",
        fail_audit,
        raising=False,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        _login(client, users["secretariat"])
        response = client.post("/api/v1/action-items", json=payload)

    assert response.status_code == 500
    assert response.json()["detail"] == "Action Item and audit event could not be saved"
    assert session.query(ActionItem).count() == 0
    assert session.query(ActionItemAssignment).count() == 0
    assert session.query(ActionItemStatusHistory).count() == 0
    assert session.query(AuditEvent).filter_by(action="action_item.created").count() == 0


def test_assignment_audit_failure_rolls_back_assignment_and_version(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import action_items as action_item_service

    session, users, refs = action_item_context

    def fail_audit(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("synthetic assignment audit failure")

    monkeypatch.setattr(
        action_item_service,
        "append_action_item_assignment_changed_event",
        fail_audit,
    )
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
    with TestClient(app, raise_server_exceptions=False) as client:
        _login(client, users["secretariat"])
        response = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "pic_origin_unit_id": str(refs["unit_id"]),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
            },
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Action Item and audit event could not be saved"
    assignments = session.query(ActionItemAssignment).filter_by(action_item_id=UUID(created["id"]))
    assert assignments.count() == 1
    item = session.get(ActionItem, UUID(created["id"]))
    assert item is not None
    assert item.version == 1
    assert (
        session.query(AuditEvent)
        .filter_by(
            action="action_item.assignment_changed",
            object_id=UUID(created["id"]),
        )
        .count()
        == 0
    )


def test_status_audit_failure_rolls_back_status_and_history(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import action_items as action_item_service

    session, users, refs = action_item_context

    def fail_audit(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("synthetic status audit failure")

    monkeypatch.setattr(
        action_item_service,
        "append_action_item_status_changed_event",
        fail_audit,
        raising=False,
    )
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
    notifications_before = session.query(Notification).count()
    with TestClient(app, raise_server_exceptions=False) as client:
        _login(client, users["secretariat"])
        response = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "TERKENDALA"},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Action Item and audit event could not be saved"
    item = session.get(ActionItem, UUID(created["id"]))
    assert item is not None and item.official_status == ActionItemStatus.BELUM_DIMULAI
    history = (
        session.query(ActionItemStatusHistory)
        .filter_by(action_item_id=UUID(created["id"]))
        .order_by(ActionItemStatusHistory.event_number)
        .all()
    )
    assert [row.new_status for row in history] == [ActionItemStatus.BELUM_DIMULAI]
    assert session.query(Notification).count() == notifications_before
    assert (
        session.query(AuditEvent)
        .filter_by(action="action_item.status_changed", object_id=UUID(created["id"]))
        .count()
        == 0
    )


@pytest.mark.parametrize(
    "user_name",
    ["pic_main", "super_admin", "mixed_admin_secretariat", "other_rector", "mixed_rector_pic"],
)
def test_disposition_creation_requires_business_role_and_meeting_scope(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    user_name: str,
) -> None:
    session, users, refs = action_item_context
    payload = _disposition_payload(session, users, refs)
    with TestClient(app) as client:
        _login(client, users[user_name])
        response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert response.status_code == 403
    assert session.query(Disposition).count() == 0
    assert session.query(AuditEvent).filter_by(action="disposition.created").count() == 0


def test_disposition_rejects_source_from_another_meeting(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _disposition_payload(session, users, refs)
    payload["source_decision_id"] = str(refs["other_decision_id"])
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert response.status_code == 422
    assert (
        response.json()["detail"] == "Disposition source must belong to this meeting and revision"
    )
    assert session.query(Disposition).count() == 0
    assert session.query(AuditEvent).filter_by(action="disposition.created").count() == 0


def test_disposition_rejects_superseded_minutes_revision(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    from app.models.meeting import MinutesRevision

    session.add(
        MinutesRevision(
            meeting_id=refs["meeting_id"],
            revision_number=2,
            format_version=2,
            content=None,
            created_by_id=users["secretariat"].id,
        )
    )
    session.commit()
    payload = _disposition_payload(session, users, refs)
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Disposition source minutes revision is no longer active"
    assert session.query(Disposition).count() == 0
    assert session.query(AuditEvent).filter_by(action="disposition.created").count() == 0


def test_disposition_rejects_duplicate_and_inactive_targets(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    payload = _disposition_payload(session, users, refs)
    payload["targets"] = [
        {"target_type": "USER", "user_id": str(users["pic_support"].id)},
        {"target_type": "USER", "user_id": str(users["pic_support"].id)},
    ]
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        duplicate_response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert duplicate_response.status_code == 422
    assert session.query(Disposition).count() == 0

    payload["targets"] = [{"target_type": "USER", "user_id": str(users["pic_unassigned"].id)}]
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        inactive_response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert inactive_response.status_code == 422
    assert session.query(Disposition).count() == 0
    assert session.query(AuditEvent).filter_by(action="disposition.created").count() == 0


def test_disposition_audit_failure_rolls_back_disposition_and_targets(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import dispositions as disposition_service

    session, users, refs = action_item_context
    payload = _disposition_payload(session, users, refs)

    def fail_audit(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("synthetic audit write failure")

    monkeypatch.setattr(disposition_service, "append_disposition_created_event", fail_audit)
    with TestClient(app, raise_server_exceptions=False) as client:
        _login(client, users["secretariat"])
        response = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=payload,
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Disposition and audit event could not be saved"
    assert session.query(Disposition).count() == 0
    assert session.query(DispositionTarget).count() == 0
    assert session.query(AuditEvent).filter_by(action="disposition.created").count() == 0


def test_write_requires_csrf(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        client.headers.pop("X-CSRF-Token")
        response = client.post(
            "/api/v1/action-items",
            json=_task_payload(refs, main_pic_user_id=str(users["pic_main"].id)),
        )

    assert response.status_code == 403


def test_assignment_history_keeps_old_main_and_adds_supporting_pic(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        supporting = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "pic_origin_unit_id": str(refs["unit_id"]),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
                "reason": "Dukungan pelaksanaan",
            },
        )
        replaced = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_no_membership"].id),
                "assignment_role": "MAIN",
                "expected_version": 2,
                "reason": "Perubahan penanggung jawab",
            },
        )

    assert supporting.status_code == 201, supporting.text
    assert replaced.status_code == 201, replaced.text
    history = (
        session.query(ActionItemAssignment).filter_by(action_item_id=UUID(created["id"])).all()
    )
    assert len(history) == 3
    assert sum(row.ended_at is None and row.assignment_role == "MAIN" for row in history) == 1
    assert sum(row.ended_at is None and row.assignment_role == "SUPPORTING" for row in history) == 1
    replacement = next(
        row for row in history if row.assignee_user_id == users["pic_no_membership"].id
    )
    assert replacement.pic_origin_unit_id is None


def test_secretariat_can_replace_main_and_preserves_assignment_history(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        replaced = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "pic_origin_unit_id": str(refs["unit_id"]),
                "assignment_role": "MAIN",
                "expected_version": 1,
                "reason": "Rotasi penanggung jawab",
            },
        )

    assert replaced.status_code == 201, replaced.text
    rows = session.query(ActionItemAssignment).filter_by(action_item_id=UUID(created["id"])).all()
    assert len(rows) == 2
    ended = next(row for row in rows if row.ended_at is not None)
    active = next(row for row in rows if row.ended_at is None)
    assert ended.assignee_user_id == users["pic_main"].id
    assert ended.end_reason == "Rotasi penanggung jawab"
    assert active.assignee_user_id == users["pic_support"].id
    assert active.assignment_role == "MAIN"


def test_assignment_changes_are_audited_with_redacted_before_and_after_values(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    cross_unit = OrganizationUnit(unit_code="AUDIT-UNIT", name="Synthetic Audit Unit")
    session.add(cross_unit)
    session.flush()
    session.add(
        UserUnitMembership(
            user_id=users["mixed_rector_pic"].id,
            unit_id=cross_unit.id,
            valid_from=datetime.now(UTC).replace(year=datetime.now(UTC).year - 1),
        )
    )
    session.commit()

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        supporting = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "pic_origin_unit_id": str(refs["unit_id"]),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
                "reason": "Private assignment note must not enter the audit payload",
            },
        )
        replacement = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["mixed_rector_pic"].id),
                "pic_origin_unit_id": str(cross_unit.id),
                "assignment_role": "MAIN",
                "expected_version": 2,
                "reason": "Private replacement note must not enter the audit payload",
            },
        )
        ended = client.post(
            f"/api/v1/action-items/{created['id']}/assignments/{supporting.json()['id']}/end",
            json={
                "expected_version": 3,
                "reason": "Private end note must not enter the audit payload",
            },
        )

    assert supporting.status_code == 201, supporting.text
    assert replacement.status_code == 201, replacement.text
    assert ended.status_code == 200, ended.text
    original_assignment = session.scalar(
        select(ActionItemAssignment).where(
            ActionItemAssignment.action_item_id == UUID(created["id"]),
            ActionItemAssignment.assignee_user_id == users["pic_main"].id,
        )
    )
    assert original_assignment is not None
    events = session.scalars(
        select(AuditEvent).where(
            AuditEvent.action == "action_item.assignment_changed",
            AuditEvent.object_id == UUID(created["id"]),
        )
    ).all()
    by_operation = {}
    for audit_event in events:
        assert audit_event.after_values is not None
        by_operation[audit_event.after_values["operation"]] = audit_event
    assert set(by_operation) == {"ASSIGNED", "REPLACED", "ENDED"}

    assigned = by_operation["ASSIGNED"]
    assert assigned.actor_user_id == users["secretariat"].id
    assert assigned.actor_roles == ["SEKRETARIAT"]
    assert assigned.result == "SUCCEEDED"
    assert assigned.correlation_id is not None
    assert assigned.before_values is None
    assert assigned.after_values == {
        "operation": "ASSIGNED",
        "assignment_id": supporting.json()["id"],
        "assignee_user_id": str(users["pic_support"].id),
        "assignment_role": "SUPPORTING",
        "pic_origin_unit_id": str(refs["unit_id"]),
    }

    replaced = by_operation["REPLACED"]
    assert replaced.before_values == {
        "assignment_id": str(original_assignment.id),
        "assignee_user_id": str(users["pic_main"].id),
        "assignment_role": "MAIN",
        "pic_origin_unit_id": str(refs["unit_id"]),
    }
    assert replaced.after_values == {
        "operation": "REPLACED",
        "assignment_id": replacement.json()["id"],
        "assignee_user_id": str(users["mixed_rector_pic"].id),
        "assignment_role": "MAIN",
        "pic_origin_unit_id": str(cross_unit.id),
    }

    ended_event = by_operation["ENDED"]
    assert ended_event.before_values == {
        key: value for key, value in assigned.after_values.items() if key != "operation"
    }
    assert ended_event.after_values == {
        "operation": "ENDED",
        "assignment_id": supporting.json()["id"],
        "ended_by_user_id": str(users["secretariat"].id),
    }
    assert all(
        "reason" not in (event.before_values or {}) | (event.after_values or {}) for event in events
    )
    assert "Private" not in str([event.before_values for event in events])
    assert "Private" not in str([event.after_values for event in events])


def test_assignment_audit_preserves_unknown_legacy_pic_origin_as_null() -> None:
    event = AuditEventCreate(
        actor_user_id=uuid4(),
        actor_roles=["SEKRETARIAT"],
        action="action_item.assignment_changed",
        object_type="action_item",
        object_id=uuid4(),
        result="SUCCEEDED",
        before_values={
            "assignment_id": str(uuid4()),
            "assignee_user_id": str(uuid4()),
            "assignment_role": "MAIN",
            "pic_origin_unit_id": None,
        },
        after_values={
            "operation": "REPLACED",
            "assignment_id": str(uuid4()),
            "assignee_user_id": str(uuid4()),
            "assignment_role": "MAIN",
            "pic_origin_unit_id": str(uuid4()),
        },
    )

    assert event.before_values is not None
    assert event.before_values["pic_origin_unit_id"] is None


def test_meeting_leaders_cannot_manage_assignments_but_operational_manager_can(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    cross_unit = OrganizationUnit(unit_code="CROSS-UNIT", name="Synthetic Cross Unit")
    session.add(cross_unit)
    session.flush()
    session.add(
        UserUnitMembership(
            user_id=users["mixed_rector_pic"].id,
            unit_id=cross_unit.id,
            valid_from=datetime.now(UTC).replace(year=datetime.now(UTC).year - 1),
        )
    )
    session.commit()
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        added = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["mixed_rector_pic"].id),
                "pic_origin_unit_id": str(cross_unit.id),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
                "reason": "Dukungan pimpinan",
            },
        )
        assert added.status_code == 403, added.text
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        added = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["mixed_rector_pic"].id),
                "pic_origin_unit_id": str(cross_unit.id),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
                "reason": "Dukungan pimpinan",
            },
        )
        assert added.status_code == 201, added.text
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["other_rector"])
        denied_end = client.post(
            f"/api/v1/action-items/{created['id']}/assignments/{added.json()['id']}/end",
            json={"expected_version": 2, "reason": "Tidak berwenang"},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        ended = client.post(
            f"/api/v1/action-items/{created['id']}/assignments/{added.json()['id']}/end",
            json={"expected_version": 2, "reason": "Dukungan selesai"},
        )

    assert added.status_code == 201, added.text
    assert added.json()["pic_origin_unit"] == {
        "id": str(cross_unit.id),
        "unit_code": cross_unit.unit_code,
        "name": cross_unit.name,
    }
    assert denied_end.status_code == 403
    assert ended.status_code == 200, ended.text
    assert ended.json()["ended_by_user_id"] == str(users["secretariat"].id)
    persisted_assignment = session.get(ActionItemAssignment, UUID(added.json()["id"]))
    assert persisted_assignment is not None
    assert persisted_assignment.assignee_user_id == users["mixed_rector_pic"].id
    assert persisted_assignment.ended_by_user_id == users["secretariat"].id


def test_pic_can_report_progress_but_cannot_change_official_status_or_read_unassigned_task(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Pekerjaan dimulai", "progress_percent": 20},
        )
        status_change = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "SELESAI"},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_support"])
        unassigned_detail = client.get(f"/api/v1/action-items/{created['id']}")

    assert progress.status_code == 201, progress.text
    assert status_change.status_code == 403
    assert unassigned_detail.status_code == 404
    task = session.get(ActionItem, UUID(created["id"]))
    assert task is not None and task.official_status == "BELUM_DIMULAI"
    assert session.query(ActionItemStatusHistory).filter_by(action_item_id=task.id).count() == 1


def test_final_meeting_can_still_receive_action_item_progress_and_status_updates(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        meeting = session.get(Meeting, refs["meeting_id"])
        assert meeting is not None
        meeting.status = MeetingStatus.FINAL
        meeting.finalized_at = datetime.now(UTC)
        meeting.finalized_by_id = users["secretariat"].id
        session.commit()

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres setelah final", "progress_percent": 50},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["manager_legal"])
        status_change = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "BERPROSES"},
        )

    assert progress.status_code == 201, progress.text
    assert status_change.status_code == 200, status_change.text
    task = session.get(ActionItem, UUID(created["id"]))
    assert task is not None and task.official_status == ActionItemStatus.BERPROSES


def test_verified_action_item_rejects_mutations_and_preserves_history(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        support = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
            },
        )
        assert support.status_code == 201, support.text

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Hasil siap diverifikasi", "completion_requested": True},
        )
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        from app.services.action_items import record_evidence_scan_result

        record_evidence_scan_result(
            session,
            UUID(upload.json()["id"]),
            clean=True,
            scanner_name="synthetic-test-scanner",
            scanner_version="1",
            scanned_sha256=upload.json()["sha256"],
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["manager_legal"])
        verified = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 2,
                "progress_update_id": progress.json()["id"],
                "outcome": "VERIFIED",
            },
        )
        assert verified.status_code == 200, verified.text

        action_item_id = UUID(created["id"])
        task = session.get(ActionItem, action_item_id)
        assert task is not None
        assert task.official_status == ActionItemStatus.SELESAI
        assert task.completed_at is not None

        def current_version() -> int:
            session.expire_all()
            current = session.get(ActionItem, action_item_id)
            assert current is not None
            return current.version

        progress_id = progress.json()["id"]
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress_after_completion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres setelah selesai"},
        )
        file_after_completion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/{progress_id}/evidence/files",
            files={"file": ("tambahan.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        link_after_completion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/{progress_id}/evidence/links",
            json={"url": "https://example.test/after-completion"},
        )

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["manager_legal"])
        assignment_after_completion = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_no_membership"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": current_version(),
            },
        )
        end_assignment_after_completion = client.post(
            f"/api/v1/action-items/{created['id']}/assignments/{support.json()['id']}/end",
            json={"expected_version": current_version()},
        )
        reopen_after_completion = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={
                "expected_version": current_version(),
                "to_status": "BERPROSES",
                "note": "Reopen normal tidak diizinkan",
            },
        )

    get_settings.cache_clear()
    assert progress.status_code == 201, progress.text
    assert upload.status_code == 201, upload.text
    assert progress_after_completion.status_code == 409
    assert file_after_completion.status_code == 409
    assert link_after_completion.status_code == 409
    assert assignment_after_completion.status_code == 409
    assert end_assignment_after_completion.status_code == 409
    assert reopen_after_completion.status_code == 409

    session.expire_all()
    task = session.get(ActionItem, action_item_id)
    assert task is not None
    assert task.official_status == ActionItemStatus.SELESAI
    assert task.completed_at is not None
    assert session.query(ProgressUpdate).filter_by(action_item_id=action_item_id).count() == 1
    assert session.query(ActionItemEvidence).filter_by(action_item_id=action_item_id).count() == 1
    assert session.query(ActionItemAssignment).filter_by(action_item_id=action_item_id).count() == 2
    assert (
        session.query(ActionItemStatusHistory).filter_by(action_item_id=action_item_id).count() == 2
    )
    assert (
        session.query(CompletionVerification).filter_by(action_item_id=action_item_id).count() == 1
    )
    assert session.query(AuditEvent).filter_by(object_id=action_item_id).count() == 3


def test_soft_deleted_action_item_rejects_mutations_and_preserves_history(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        support = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
            },
        )
        assert support.status_code == 201, support.text

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Riwayat sebelum penghapusan", "completion_requested": True},
        )
        link = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/links",
            json={"url": "https://example.test/before-deletion"},
        )
        assert progress.status_code == 201, progress.text
        assert link.status_code == 201, link.text

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        deleted = client.delete(
            f"/api/v1/action-items/{created['id']}?expected_version=2",
        )
        assert deleted.status_code == 200, deleted.text

        action_item_id = UUID(created["id"])
        assignment_snapshot = [
            (row.id, row.ended_at, row.ended_by_user_id)
            for row in session.query(ActionItemAssignment)
            .filter_by(action_item_id=action_item_id)
            .order_by(ActionItemAssignment.started_at)
        ]
        progress_snapshot = (
            session.query(ProgressUpdate).filter_by(action_item_id=action_item_id).count()
        )
        evidence_snapshot = (
            session.query(ActionItemEvidence).filter_by(action_item_id=action_item_id).count()
        )
        status_history_snapshot = (
            session.query(ActionItemStatusHistory).filter_by(action_item_id=action_item_id).count()
        )
        audit_snapshot = session.query(AuditEvent).filter_by(object_id=action_item_id).count()

        def current_version() -> int:
            session.expire_all()
            current = session.get(ActionItem, action_item_id)
            assert current is not None
            return current.version

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Tidak boleh ditambahkan"},
        )
        file_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("tambahan.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        link_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/links",
            json={"url": "https://example.test/after-deletion"},
        )

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["manager_legal"])
        update_after_deletion = client.patch(
            f"/api/v1/action-items/{created['id']}",
            json={
                "expected_version": current_version(),
                "title": "Judul setelah soft-delete",
                "description": "Tidak boleh diperbarui",
                "output_expected": None,
                "due_date": None,
                "priority": "Penting",
            },
        )
        assignment_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_no_membership"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": current_version(),
            },
        )
        end_assignment_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/assignments/{support.json()['id']}/end",
            json={"expected_version": current_version()},
        )
        status_after_deletion = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": current_version(), "to_status": "TERKENDALA"},
        )
        verification_after_deletion = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": current_version(),
                "progress_update_id": progress.json()["id"],
                "outcome": "NEEDS_REVISION",
                "review_note": "Tidak boleh diverifikasi setelah soft-delete",
            },
        )
        delete_after_deletion = client.delete(
            f"/api/v1/action-items/{created['id']}?expected_version={current_version()}",
        )

    assert progress_after_deletion.status_code == 404
    assert file_after_deletion.status_code == 404
    assert link_after_deletion.status_code == 404
    assert update_after_deletion.status_code == 404
    assert assignment_after_deletion.status_code == 404
    assert end_assignment_after_deletion.status_code == 404
    assert status_after_deletion.status_code == 404
    assert verification_after_deletion.status_code == 404
    assert delete_after_deletion.status_code == 404

    session.expire_all()
    task = session.get(ActionItem, action_item_id)
    assert task is not None and task.deleted_at is not None
    assert [
        (row.id, row.ended_at, row.ended_by_user_id)
        for row in session.query(ActionItemAssignment)
        .filter_by(action_item_id=action_item_id)
        .order_by(ActionItemAssignment.started_at)
    ] == assignment_snapshot
    assert (
        session.query(ProgressUpdate).filter_by(action_item_id=action_item_id).count()
        == progress_snapshot
    )
    assert (
        session.query(ActionItemEvidence).filter_by(action_item_id=action_item_id).count()
        == evidence_snapshot
    )
    assert (
        session.query(ActionItemStatusHistory).filter_by(action_item_id=action_item_id).count()
        == status_history_snapshot
    )
    assert session.query(AuditEvent).filter_by(object_id=action_item_id).count() == audit_snapshot


def test_incomplete_action_item_blocks_meeting_archival(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        _create_task(client, refs, users["pic_main"])
        meeting = session.get(Meeting, refs["meeting_id"])
        assert meeting is not None
        meeting.status = MeetingStatus.FINAL
        meeting.finalized_at = datetime.now(UTC)
        meeting.finalized_by_id = users["secretariat"].id
        session.commit()

        archive = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/transition",
            json={"to_status": "ARCHIVED"},
        )

    assert archive.status_code == 409, archive.text
    session.refresh(meeting)
    assert meeting.status is MeetingStatus.FINAL


def test_archived_meeting_rejects_action_item_and_disposition_mutations(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Mohon verifikasi", "completion_requested": True},
        )
        assert progress.status_code == 201, progress.text

        meeting = session.get(Meeting, refs["meeting_id"])
        assert meeting is not None
        meeting.status = MeetingStatus.ARCHIVED
        meeting.started_at = datetime.now(UTC)
        meeting.finalized_at = datetime.now(UTC)
        meeting.finalized_by_id = users["secretariat"].id
        session.commit()

        progress_after_archive = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Perubahan setelah arsip"},
        )
        evidence_after_archive = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/links",
            json={"url": "https://1drv.ms/s/archived-synthetic"},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["manager_legal"])
        status_after_archive = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "BERPROSES"},
        )
        verification_after_archive = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": progress.json()["id"],
                "outcome": "NEEDS_REVISION",
                "review_note": "Perubahan setelah arsip",
            },
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        assignment_after_archive = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
            },
        )
        disposition_after_archive = client.post(
            f"/api/v1/meetings/{refs['meeting_id']}/dispositions",
            json=_disposition_payload(session, users, refs),
        )
        detail_after_archive = client.get(f"/api/v1/action-items/{created['id']}")

    assert progress_after_archive.status_code == 409
    assert evidence_after_archive.status_code == 409
    assert status_after_archive.status_code == 409
    assert verification_after_archive.status_code == 409
    assert assignment_after_archive.status_code == 409
    assert disposition_after_archive.status_code == 409
    assert detail_after_archive.status_code == 200
    task = session.get(ActionItem, UUID(created["id"]))
    assert task is not None
    assert task.official_status == ActionItemStatus.BELUM_DIMULAI


def test_reporting_leader_can_read_scoped_task_but_other_leader_cannot(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        scoped = client.get(f"/api/v1/action-items/{created['id']}")
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["other_rector"])
        outside_scope = client.get(f"/api/v1/action-items/{created['id']}")

    assert scoped.status_code == 200
    assert outside_scope.status_code == 404


def test_rektor_and_warek_can_submit_progress_when_assigned(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        supporting = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["pic_support"].id),
                "pic_origin_unit_id": str(refs["unit_id"]),
                "assignment_role": "SUPPORTING",
                "expected_version": 1,
                "reason": "Dukungan pelaksanaan",
            },
        )
        assert supporting.status_code == 201
        rector_assignment = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["rector"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": 2,
            },
        )
        assert rector_assignment.status_code == 201, rector_assignment.text
        warek_assignment = client.post(
            f"/api/v1/action-items/{created['id']}/assignments",
            json={
                "assignee_user_id": str(users["warek"].id),
                "assignment_role": "SUPPORTING",
                "expected_version": 3,
            },
        )
        assert warek_assignment.status_code == 201, warek_assignment.text

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_support"])
        support_update = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres PIC pendukung", "progress_percent": 30},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        rector_update = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres dari Rektor", "completion_requested": True},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["warek"])
        warek_update = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres PIC pendukung", "progress_percent": 40},
        )
        warek_list = client.get("/api/v1/action-items")
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["other_rector"])
        outside_scope = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Tidak dalam scope"},
        )

    assert rector_update.status_code == 201, rector_update.text
    assert rector_update.json()["submitted_as"] == "PIC"
    assert rector_update.json()["assignment_id"] == rector_assignment.json()["id"]
    assert rector_update.json()["completion_requested"] is True
    assert support_update.status_code == 201, support_update.text
    assert support_update.json()["submitted_as"] == "PIC"
    assert support_update.json()["assignment_id"] == supporting.json()["id"]
    assert warek_update.status_code == 201, warek_update.text
    assert warek_update.json()["submitted_as"] == "PIC"
    assert warek_update.json()["assignment_id"] == warek_assignment.json()["id"]
    listed_item = next(item for item in warek_list.json() if item["id"] == created["id"])
    assert listed_item["official_status"] == "BELUM_DIMULAI"
    assert outside_scope.status_code == 404


@pytest.mark.parametrize("user_name", ["rector", "warek"])
def test_reporting_leaders_cannot_submit_progress_without_active_assignment(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]], user_name: str
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users[user_name])
        readable = client.get(f"/api/v1/action-items/{created['id']}")
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Belum ditugaskan"},
        )

    assert readable.status_code == 200
    assert progress.status_code == 403


def test_assigned_manager_retains_official_status_authority(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["mixed_manager_pic"])
        created = _create_task(client, refs, users["mixed_manager_pic"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["mixed_manager_pic"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Progres sebagai PIC yang ditugaskan"},
        )
        status_change = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "BERPROSES"},
        )

    assert progress.status_code == 201, progress.text
    assert progress.json()["submitted_as"] == "PIC"
    assert status_change.status_code == 200, status_change.text
    assert status_change.json()["official_status"] == "BERPROSES"


def test_secretariat_with_leadership_role_cannot_report_outside_reporting_scope(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat_leader"])
        response = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Tidak memiliki jalur pelaporan aktif"},
        )

    assert response.status_code == 403


def test_progress_evidence_upload_download_is_private_and_authorized(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["rector"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Menyampaikan bukti", "completion_requested": True},
        )
        assert progress.status_code == 201, progress.text
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/x-untrusted")},
        )
        rejected_upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("rejected.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        link = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/links",
            json={"url": "https://1drv.ms/s/synthetic"},
        )
        evidence_id = upload.json()["id"]
        rejected_evidence_id = rejected_upload.json()["id"]
        assert "storage_key" not in upload.json()
        download = client.get(f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}")
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["other_rector"])
        forbidden_download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}"
        )

    assert upload.status_code == 201, upload.text
    assert upload.json()["content_type"] == "application/pdf"
    assert rejected_upload.status_code == 201, rejected_upload.text
    assert link.status_code == 201, link.text
    assert upload.json()["scan_status"] == "PENDING"
    assert download.status_code == 423
    assert download.content != b"%PDF-1.7\n%%EOF"
    assert forbidden_download.status_code == 404
    from app.services.action_items import record_evidence_scan_result

    record_evidence_scan_result(
        session,
        UUID(evidence_id),
        clean=True,
        scanner_name="synthetic-test-scanner",
        scanner_version="1",
        scanned_sha256=upload.json()["sha256"],
    )
    record_evidence_scan_result(
        session,
        UUID(rejected_evidence_id),
        clean=False,
        scanner_name="synthetic-test-scanner",
        scanner_version="1",
        scanned_sha256=rejected_upload.json()["sha256"],
    )
    client.cookies.clear()
    client.headers.clear()
    with TestClient(app) as client:
        _login(client, users["rector"])
        clean_download = client.get(f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}")
        rejected_download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{rejected_evidence_id}"
        )

    assert clean_download.status_code == 200
    assert clean_download.content == b"%PDF-1.7\n%%EOF"
    assert clean_download.headers["content-disposition"] == 'attachment; filename="hasil.pdf"'
    assert clean_download.headers["cache-control"] == "private, no-store"
    assert clean_download.headers["x-content-type-options"] == "nosniff"
    assert rejected_download.status_code == 423

    file_evidence = session.get(ActionItemEvidence, UUID(evidence_id))
    assert file_evidence is not None and file_evidence.storage_key is not None
    scan = session.scalar(
        select(ActionItemEvidenceScan)
        .where(ActionItemEvidenceScan.evidence_id == file_evidence.id)
        .order_by(ActionItemEvidenceScan.event_number.desc())
        .limit(1)
    )
    assert scan is not None
    stored_file = tmp_path / "private-evidence" / file_evidence.storage_key
    scan.scanned_sha256 = "0" * 64
    session.commit()
    with TestClient(app) as client:
        _login(client, users["rector"])
        mismatched_scan_download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}"
        )
    assert mismatched_scan_download.status_code == 423

    scan.scanned_sha256 = upload.json()["sha256"]
    session.commit()
    stored_file.write_bytes(b"%PDF-1.7\nchanged after scan\n%%EOF")
    with TestClient(app) as client:
        _login(client, users["rector"])
        modified_file_download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}"
        )
    assert modified_file_download.status_code == 500
    stored_file.unlink()
    with TestClient(app) as client:
        _login(client, users["rector"])
        missing_file_download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}"
        )
    assert missing_file_download.status_code == 500

    assert not (tmp_path / "private-evidence" / "hasil.pdf").exists()
    get_settings.cache_clear()


@pytest.mark.skipif(
    os.environ.get("SITARA_CLAMAV_DAEMON_E2E") != "1",
    reason="requires the isolated disposable ClamAV daemon harness",
)
def test_clamav_daemon_retries_pending_evidence_after_scanner_recovery(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_path = Path(os.environ["SITARA_CLAMAV_E2E_CONTROL_PATH"])
    storage_root = Path(os.environ["ACTION_ITEM_EVIDENCE_STORAGE_PATH"])
    safe_path = control_path / "daemon-safe.pdf"
    safe_content = b"%PDF-1.7\nSynthetic ClamAV evidence\n%%EOF\n"
    eicar_content = bytes(
        (
            88,
            53,
            79,
            33,
            80,
            37,
            64,
            65,
            80,
            91,
            52,
            92,
            80,
            90,
            88,
            53,
            52,
            40,
            80,
            94,
            41,
            55,
            67,
            67,
            41,
            55,
            125,
            36,
            69,
            73,
            67,
            65,
            82,
            45,
            83,
            84,
            65,
            78,
            68,
            65,
            82,
            68,
            45,
            65,
            78,
            84,
            73,
            86,
            73,
            82,
            85,
            83,
            45,
            84,
            69,
            83,
            84,
            45,
            70,
            73,
            76,
            69,
            33,
            36,
            72,
            43,
            72,
            42,
        )
    )
    assert len(eicar_content) == 68
    safe_path.write_bytes(safe_content)
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(storage_root))
    get_settings.cache_clear()

    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        other_task = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Bukti untuk pengujian daemon ClamAV"},
        )
        assert progress.status_code == 201, progress.text
        upload_path = (
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files"
        )
        safe_upload = client.post(
            upload_path,
            files={"file": (safe_path.name, BytesIO(safe_path.read_bytes()), "application/pdf")},
        )
        assert safe_upload.status_code == 201, safe_upload.text
        safe_evidence_id = UUID(safe_upload.json()["id"])
        assert safe_upload.json()["scan_status"] == "PENDING"
        assert "storage_key" not in safe_upload.json()

        safe_download_path = f"/api/v1/action-items/{created['id']}/evidence/{safe_evidence_id}"
        assert client.get(safe_download_path).status_code == 423
        cross_task_download = client.get(
            f"/api/v1/action-items/{other_task['id']}/evidence/{safe_evidence_id}"
        )
        assert cross_task_download.status_code == 404

        (control_path / "safe-pending").touch()
        recovery_marker = control_path / "recovery-ready"
        recovery_deadline = time.monotonic() + 60
        while not recovery_marker.is_file() and time.monotonic() < recovery_deadline:
            time.sleep(0.1)
        assert recovery_marker.is_file(), "ClamAV recovery was not signalled by the harness"

        def wait_for_scan_status(evidence_id: UUID, expected_status: str) -> ActionItemEvidenceScan:
            scan_deadline = time.monotonic() + 90
            while time.monotonic() < scan_deadline:
                with Session(session.get_bind()) as poll_session:
                    scan = poll_session.scalar(
                        select(ActionItemEvidenceScan)
                        .where(ActionItemEvidenceScan.evidence_id == evidence_id)
                        .order_by(ActionItemEvidenceScan.event_number.desc())
                        .limit(1)
                    )
                if scan is not None and scan.scan_status == expected_status:
                    return scan
                time.sleep(0.1)
            pytest.fail(f"Evidence did not reach the {expected_status} scan status")

        safe_scan = wait_for_scan_status(safe_evidence_id, "CLEAN")
        assert safe_scan.scan_status == "CLEAN"
        assert safe_scan.scanned_sha256 == safe_upload.json()["sha256"]
        assert safe_scan.scanned_sha256 == hashlib.sha256(safe_content).hexdigest()
        assert safe_scan.scanner_name == "ClamAV"
        assert safe_scan.scanner_version and safe_scan.scanner_version.startswith("ClamAV 1.5.4/")

        eicar_upload = client.post(
            upload_path,
            files={"file": ("daemon-eicar.txt", BytesIO(eicar_content), "text/plain")},
        )
        assert eicar_upload.status_code == 201, eicar_upload.text
        eicar_evidence_id = UUID(eicar_upload.json()["id"])
        assert eicar_upload.json()["scan_status"] == "PENDING"
        assert "storage_key" not in eicar_upload.json()
        eicar_download_path = f"/api/v1/action-items/{created['id']}/evidence/{eicar_evidence_id}"
        assert client.get(eicar_download_path).status_code == 423

        eicar_scan = wait_for_scan_status(eicar_evidence_id, "REJECTED")
        assert eicar_scan.scan_status == "REJECTED"
        assert eicar_scan.scanned_sha256 == eicar_upload.json()["sha256"]
        assert eicar_scan.scanned_sha256 == hashlib.sha256(eicar_content).hexdigest()
        assert eicar_scan.scanner_name == "ClamAV"
        assert eicar_scan.scanner_version == safe_scan.scanner_version

        client.cookies.clear()
        client.headers.clear()
        unauthenticated_download = client.get(safe_download_path)
        assert unauthenticated_download.status_code == 401

        _login(client, users["other_rector"])
        out_of_scope_download = client.get(safe_download_path)
        assert out_of_scope_download.status_code == 404

        client.cookies.clear()
        client.headers.clear()
        _login(client, users["rector"])
        clean_download = client.get(safe_download_path)
        rejected_download = client.get(eicar_download_path)

    assert clean_download.status_code == 200
    assert clean_download.content == safe_content
    assert clean_download.headers["cache-control"] == "private, no-store"
    assert rejected_download.status_code == 423
    assert rejected_download.content != eicar_content
    assert storage_root.stat().st_mode & 0o777 == 0o700
    assert not (storage_root / safe_path.name).exists()

    safe_evidence = session.get(ActionItemEvidence, safe_evidence_id)
    assert safe_evidence is not None and safe_evidence.storage_key is not None
    stored_file = storage_root / safe_evidence.storage_key
    altered_content = safe_content.replace(b"Synthetic", b"synthetic", 1)
    assert len(altered_content) == len(safe_content)
    stored_file.write_bytes(altered_content)

    with TestClient(app) as client:
        _login(client, users["pic_main"])
        completion_request = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={
                "report_text": "Meminta verifikasi setelah file berubah",
                "completion_requested": True,
            },
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        verification = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": completion_request.json()["id"],
                "outcome": "VERIFIED",
            },
        )

    assert completion_request.status_code == 201, completion_request.text
    assert verification.status_code == 409
    get_settings.cache_clear()


@pytest.mark.skipif(
    os.environ.get("SITARA_CLAMAV_HTTP_E2E") != "1",
    reason="requires the isolated Uvicorn/ClamAV Docker Compose harness",
)
def test_clamav_http_upload_is_scanned_by_compose_worker(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    api_url = os.environ["SITARA_CLAMAV_HTTP_E2E_BASE_URL"]
    control_path = Path(os.environ["SITARA_CLAMAV_HTTP_E2E_CONTROL_PATH"])
    control_path.mkdir(parents=True, exist_ok=True)
    session, users, refs = action_item_context
    evidence_content = b"%PDF-1.7\nSynthetic Uvicorn evidence\n%%EOF\n"
    eicar_content = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    assert len(eicar_content) == 68

    with httpx.Client(base_url=api_url, timeout=10.0) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "service": "sitara-api"}

        def login(user: User) -> None:
            response = client.post(
                "/api/v1/auth/login",
                json={"email": user.email, "password": "synthetic-password"},
            )
            assert response.status_code == 200, response.text
            csrf_token = client.cookies.get("sitara_csrf")
            assert csrf_token
            client.headers["X-CSRF-Token"] = csrf_token

        login(users["secretariat"])
        created_response = client.post(
            "/api/v1/action-items",
            json=_task_payload(refs, main_pic_user_id=str(users["pic_main"].id)),
        )
        assert created_response.status_code == 201, created_response.text
        created = created_response.json()
        other_task_response = client.post(
            "/api/v1/action-items",
            json=_task_payload(refs, main_pic_user_id=str(users["pic_main"].id)),
        )
        assert other_task_response.status_code == 201, other_task_response.text
        other_task = other_task_response.json()
        secretariat_role = session.scalar(select(Role).where(Role.role_code == "SEKRETARIAT"))
        assert secretariat_role is not None
        users["pic_main"].roles.append(secretariat_role)
        session.commit()

        client.cookies.clear()
        client.headers.clear()
        login(users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Bukti melalui HTTP Uvicorn"},
        )
        assert progress.status_code == 201, progress.text
        other_progress = client.post(
            f"/api/v1/action-items/{other_task['id']}/progress-updates",
            json={"report_text": "Bukti terinfeksi melalui HTTP Uvicorn"},
        )
        assert other_progress.status_code == 201, other_progress.text
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("http-safe.pdf", BytesIO(evidence_content), "application/pdf")},
        )
        assert upload.status_code == 201, upload.text
        assert upload.json()["scan_status"] == "PENDING"
        assert "storage_key" not in upload.json()
        evidence_id = UUID(upload.json()["id"])
        evidence_url = f"/api/v1/action-items/{created['id']}/evidence/{evidence_id}"
        assert client.get(evidence_url).status_code == 423
        assert (
            client.get(
                f"/api/v1/action-items/{other_task['id']}/evidence/{evidence_id}"
            ).status_code
            == 404
        )

        eicar_upload = client.post(
            f"/api/v1/action-items/{other_task['id']}/progress-updates/"
            f"{other_progress.json()['id']}/evidence/files",
            files={"file": ("http-eicar.txt", BytesIO(eicar_content), "text/plain")},
        )
        assert eicar_upload.status_code == 201, eicar_upload.text
        assert eicar_upload.json()["scan_status"] == "PENDING"
        assert "storage_key" not in eicar_upload.json()
        eicar_id = UUID(eicar_upload.json()["id"])
        eicar_url = f"/api/v1/action-items/{other_task['id']}/evidence/{eicar_id}"
        assert client.get(eicar_url).status_code == 423

        pending_scan = session.scalar(
            select(ActionItemEvidenceScan)
            .where(ActionItemEvidenceScan.evidence_id == evidence_id)
            .order_by(ActionItemEvidenceScan.event_number.desc())
            .limit(1)
        )
        assert pending_scan is not None
        assert pending_scan.scan_status == "PENDING"
        eicar_pending_scan = session.scalar(
            select(ActionItemEvidenceScan)
            .where(ActionItemEvidenceScan.evidence_id == eicar_id)
            .order_by(ActionItemEvidenceScan.event_number.desc())
            .limit(1)
        )
        assert eicar_pending_scan is not None
        assert eicar_pending_scan.scan_status == "PENDING"
        (control_path / "upload-pending").touch()

        worker_ready = control_path / "worker-started"
        worker_deadline = time.monotonic() + 60
        while not worker_ready.is_file() and time.monotonic() < worker_deadline:
            time.sleep(0.1)
        assert worker_ready.is_file(), "Compose worker was not started by the harness"

        clean_scan = None
        rejected_scan = None
        scan_deadline = time.monotonic() + 45
        with Session(session.get_bind()) as poll_session:
            while time.monotonic() < scan_deadline:
                clean_scan = poll_session.scalar(
                    select(ActionItemEvidenceScan)
                    .where(ActionItemEvidenceScan.evidence_id == evidence_id)
                    .order_by(ActionItemEvidenceScan.event_number.desc())
                    .limit(1)
                )
                rejected_scan = poll_session.scalar(
                    select(ActionItemEvidenceScan)
                    .where(ActionItemEvidenceScan.evidence_id == eicar_id)
                    .order_by(ActionItemEvidenceScan.event_number.desc())
                    .limit(1)
                )
                if (
                    clean_scan is not None
                    and clean_scan.scan_status == "CLEAN"
                    and rejected_scan is not None
                    and rejected_scan.scan_status == "REJECTED"
                ):
                    break
                time.sleep(0.1)

        assert clean_scan is not None
        assert clean_scan.scan_status == "CLEAN"
        assert clean_scan.scanned_sha256 == upload.json()["sha256"]
        assert clean_scan.scanned_sha256 == hashlib.sha256(evidence_content).hexdigest()
        assert clean_scan.scanner_name == "ClamAV"
        assert rejected_scan is not None
        assert rejected_scan.scan_status == "REJECTED"
        assert rejected_scan.scanned_sha256 == eicar_upload.json()["sha256"]
        assert rejected_scan.scanned_sha256 == hashlib.sha256(eicar_content).hexdigest()
        assert rejected_scan.scanner_name == "ClamAV"
        assert client.get(eicar_url).status_code == 423

        client.cookies.clear()
        client.headers.clear()
        assert client.get(evidence_url).status_code == 401

        login(users["other_rector"])
        assert client.get(evidence_url).status_code == 404

        client.cookies.clear()
        client.headers.clear()
        login(users["rector"])
        download = client.get(evidence_url)
        rejected_download = client.get(eicar_url)
        client.cookies.clear()
        client.headers.clear()
        login(users["pic_main"])
        clean_completion = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={
                "report_text": "Pekerjaan siap diverifikasi",
                "completion_requested": True,
            },
        )
        infected_completion = client.post(
            f"/api/v1/action-items/{other_task['id']}/progress-updates",
            json={
                "report_text": "Pengajuan dengan bukti terinfeksi",
                "completion_requested": True,
            },
        )
        assert clean_completion.status_code == 201, clean_completion.text
        assert infected_completion.status_code == 201, infected_completion.text
        self_review = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": clean_completion.json()["id"],
                "outcome": "VERIFIED",
            },
        )
        assert self_review.status_code == 403

        client.cookies.clear()
        client.headers.clear()
        login(users["super_admin"])
        super_admin_download = client.get(evidence_url)

        client.cookies.clear()
        client.headers.clear()
        login(users["secretariat"])
        secretariat_download = client.get(evidence_url)
        clean_verification = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": clean_completion.json()["id"],
                "outcome": "VERIFIED",
            },
        )
        infected_verification = client.post(
            f"/api/v1/action-items/{other_task['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": infected_completion.json()["id"],
                "outcome": "VERIFIED",
            },
        )

    assert download.status_code == 200
    assert download.content == evidence_content
    assert download.headers["cache-control"] == "private, no-store"
    assert rejected_download.status_code == 423
    assert rejected_download.content != eicar_content
    assert super_admin_download.status_code == 404
    assert secretariat_download.status_code == 200
    assert secretariat_download.content == evidence_content
    assert clean_verification.status_code == 200, clean_verification.text
    assert clean_verification.json()["official_status"] == "SELESAI"
    assert infected_verification.status_code == 409


def test_super_admin_cannot_upload_or_download_evidence(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Bukti untuk pengujian akses"},
        )
        evidence = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["super_admin"])
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence/files",
            files={"file": ("lain.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        download = client.get(
            f"/api/v1/action-items/{created['id']}/evidence/{evidence.json()['id']}"
        )

    assert upload.status_code == 404
    assert download.status_code == 404
    get_settings.cache_clear()


def test_upload_transaction_failure_removes_private_file(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.services.action_items import create_file_evidence
    from sqlalchemy.exc import OperationalError

    session, users, refs = action_item_context
    storage_root = tmp_path / "private-evidence"
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(storage_root))
    get_settings.cache_clear()
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Simulasi rollback metadata"},
        )

    def fail_commit() -> None:
        raise OperationalError("insert evidence", {}, RuntimeError("synthetic failure"))

    monkeypatch.setattr(session, "commit", fail_commit)
    with pytest.raises(OperationalError):
        create_file_evidence(
            session,
            users["pic_main"],
            UUID(created["id"]),
            UUID(progress.json()["id"]),
            "hasil.pdf",
            b"%PDF-1.7\n%%EOF",
        )
    assert list(storage_root.iterdir()) == []
    get_settings.cache_clear()


def test_progress_evidence_enforces_types_size_and_five_item_limit(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    _, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Melampirkan bukti"},
        )
        evidence_path = (
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{progress.json()['id']}/evidence"
        )
        invalid_file = client.post(
            f"{evidence_path}/files",
            files={"file": ("payload.exe", BytesIO(b"MZ synthetic"), "application/octet-stream")},
        )
        oversized_file = client.post(
            f"{evidence_path}/files",
            files={
                "file": (
                    "oversized.pdf",
                    BytesIO(b"%PDF-" + b"x" * (10 * 1024 * 1024)),
                    "application/pdf",
                )
            },
        )
        uploaded_links = [
            client.post(
                f"{evidence_path}/links",
                json={"url": f"https://example.test/evidence/{index}"},
            )
            for index in range(5)
        ]
        sixth_item = client.post(
            f"{evidence_path}/links",
            json={"url": "https://example.test/evidence/overflow"},
        )
        insecure_link = client.post(
            f"{evidence_path}/links",
            json={"url": "http://example.test/evidence"},
        )

    assert all(response.status_code == 201 for response in uploaded_links)
    assert sixth_item.status_code == 409
    assert insecure_link.status_code == 422
    assert invalid_file.status_code == 415
    assert oversized_file.status_code == 413
    get_settings.cache_clear()


def test_source_revision_change_marks_task_stale_without_moving_provenance(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])

    newer_revision = MinutesRevision(
        meeting_id=refs["meeting_id"],
        revision_number=2,
        format_version=2,
        content=None,
        created_by_id=users["secretariat"].id,
    )
    session.add(newer_revision)
    session.commit()
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        response = client.get(f"/api/v1/action-items/{created['id']}")

    assert response.status_code == 200
    assert response.json()["source_revision_is_stale"] is True
    task = session.get(ActionItem, UUID(created["id"]))
    assert task is not None and task.source_minutes_revision_id == refs["revision_id"]


def test_completion_requires_verification_and_is_bound_to_report(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        created_id = created["id"]
        assert isinstance(created_id, str)
        direct_completion = client.patch(
            f"/api/v1/action-items/{created['id']}/status",
            json={"expected_version": 1, "to_status": "SELESAI"},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Hasil telah diserahkan", "completion_requested": True},
        )
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{report.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        from app.services.action_items import record_evidence_scan_result

        upload_payload = upload.json()
        evidence_id = upload_payload.get("id")
        evidence_sha256 = upload_payload.get("sha256")
        assert isinstance(evidence_id, str)
        assert isinstance(evidence_sha256, str)
        record_evidence_scan_result(
            session,
            UUID(evidence_id),
            clean=True,
            scanner_name="synthetic-test-scanner",
            scanner_version="1",
            scanned_sha256=evidence_sha256,
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        verified = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": report.json()["id"],
                "outcome": "VERIFIED",
            },
        )

    assert direct_completion.status_code == 409
    assert report.status_code == 201
    assert upload.status_code == 201, upload.text
    assert verified.status_code == 200, verified.text
    payload = verified.json()
    assert payload["official_status"] == "SELESAI"
    status_event = payload["status_history"][-1]
    verification = payload["completion_verifications"][-1]
    assert status_event["verification_id"] == verification["id"]
    assert verification["progress_update_id"] == report.json()["id"]
    task = session.get(ActionItem, UUID(created_id))
    assert task is not None and task.official_status == "SELESAI"
    status_audit = (
        session.query(AuditEvent)
        .filter_by(
            action="action_item.status_changed",
            object_id=UUID(created_id),
        )
        .one()
    )
    assert status_audit.before_values == {"official_status": "BELUM_DIMULAI"}
    assert status_audit.after_values == {
        "official_status": "SELESAI",
        "verification_id": verification["id"],
    }
    get_settings.cache_clear()


def test_verified_completion_requires_a_matching_clean_file_evidence(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Mohon verifikasi", "completion_requested": True},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        verification_path = f"/api/v1/action-items/{created['id']}/completion-verifications"
        request = {
            "expected_version": 1,
            "progress_update_id": progress.json()["id"],
            "outcome": "VERIFIED",
        }
        no_evidence = client.post(verification_path, json=request)
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        evidence_progress = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Bukti hasil pekerjaan"},
        )
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{evidence_progress.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(b"%PDF-1.7\n%%EOF"), "application/pdf")},
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        pending_evidence = client.post(verification_path, json=request)

    assert progress.status_code == 201
    assert no_evidence.status_code == 409
    assert upload.status_code == 201, upload.text
    assert upload.json()["scan_status"] == "PENDING"
    assert pending_evidence.status_code == 409

    from app.services.action_items import record_evidence_scan_result

    upload_payload = upload.json()
    evidence_id = upload_payload.get("id")
    evidence_sha256 = upload_payload.get("sha256")
    assert isinstance(evidence_id, str)
    assert isinstance(evidence_sha256, str)
    record_evidence_scan_result(
        session,
        UUID(evidence_id),
        clean=True,
        scanner_name="synthetic-test-scanner",
        scanner_version="1",
        scanned_sha256=evidence_sha256,
    )
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        verified = client.post(verification_path, json=request)

    assert verified.status_code == 200, verified.text
    assert verified.json()["official_status"] == "SELESAI"
    get_settings.cache_clear()


def test_verified_completion_rejects_file_modified_after_clean_scan(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "private-evidence"
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(storage_root))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Mohon verifikasi", "completion_requested": True},
        )
        content = b"%PDF-1.7\nsynthetic evidence\n%%EOF\n"
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{report.json()['id']}/evidence/files",
            files={"file": ("hasil.pdf", BytesIO(content), "application/pdf")},
        )

    assert report.status_code == 201
    assert upload.status_code == 201, upload.text
    from app.services.action_items import record_evidence_scan_result

    evidence_id = UUID(upload.json()["id"])
    evidence = session.get(ActionItemEvidence, evidence_id)
    assert evidence is not None and evidence.storage_key is not None
    record_evidence_scan_result(
        session,
        evidence_id,
        clean=True,
        scanner_name="synthetic-test-scanner",
        scanner_version="1",
        scanned_sha256=upload.json()["sha256"],
    )
    stored_file = storage_root / evidence.storage_key
    altered_content = b"%PDF-1.7\nsynthetic evIdence\n%%EOF\n"
    assert len(altered_content) == len(content)
    stored_file.write_bytes(altered_content)

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        verified = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": report.json()["id"],
                "outcome": "VERIFIED",
            },
        )

    assert verified.status_code == 409
    get_settings.cache_clear()


def test_assigned_pic_with_secretariat_role_cannot_review_own_completion_request(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
) -> None:
    session, users, refs = action_item_context
    secretariat_role = session.scalar(select(Role).where(Role.role_code == "SEKRETARIAT"))
    assert secretariat_role is not None

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        users["pic_main"].roles.append(secretariat_role)
        session.commit()
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={
                "report_text": "Mohon verifikasi pekerjaan sendiri",
                "completion_requested": True,
            },
        )
        review = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": report.json()["id"],
                "outcome": "NEEDS_REVISION",
                "review_note": "Tidak dapat menilai pengajuan sendiri",
            },
        )

    assert report.status_code == 201, report.text
    assert review.status_code == 403


def test_invalid_scanner_response_keeps_evidence_pending_and_undownloadable(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    content = b"%PDF-1.7\nsynthetic evidence\n%%EOF"

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={"report_text": "Evidence awaiting scan"},
        )
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{report.json()['id']}/evidence/files",
            files={"file": ("evidence.pdf", BytesIO(content), "application/pdf")},
        )

        assert report.status_code == 201, report.text
        assert upload.status_code == 201, upload.text
        evidence = session.get(ActionItemEvidence, UUID(upload.json()["id"]))
        assert evidence is not None
        assert evidence.storage_key is not None
        assert evidence.sha256 is not None

        class InvalidScanner(evidence_worker.clamd.ClamdNetworkSocket):
            def __init__(self) -> None:
                super().__init__()

            def instream(self, stream: BytesIO) -> object:
                assert stream.read() == content
                return {"stream": ("UNKNOWN", None)}

        with pytest.raises(RuntimeError, match="unrecognized scan result"):
            evidence_worker.scan_one(
                session,
                InvalidScanner(),
                evidence.id,
                evidence.storage_key,
                evidence.sha256,
            )

        download = client.get(f"/api/v1/action-items/{created['id']}/evidence/{evidence.id}")

    latest_scan = session.scalar(
        select(ActionItemEvidenceScan)
        .where(ActionItemEvidenceScan.evidence_id == evidence.id)
        .order_by(ActionItemEvidenceScan.event_number.desc())
        .limit(1)
    )
    assert latest_scan is not None
    assert latest_scan.scan_status == "PENDING"
    assert download.status_code == 423
    assert download.content != content
    get_settings.cache_clear()


def test_rejected_eicar_scan_result_cannot_verify_action_item_completion(
    action_item_context: tuple[Session, dict[str, User], dict[str, UUID]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ACTION_ITEM_EVIDENCE_STORAGE_PATH", str(tmp_path / "private-evidence"))
    get_settings.cache_clear()
    session, users, refs = action_item_context
    content = b"%PDF-1.7\nsynthetic EICAR test fixture\n%%EOF"

    with TestClient(app) as client:
        _login(client, users["secretariat"])
        created = _create_task(client, refs, users["pic_main"])
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["pic_main"])
        report = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates",
            json={
                "report_text": "Completion request with EICAR test signature",
                "completion_requested": True,
            },
        )
        upload = client.post(
            f"/api/v1/action-items/{created['id']}/progress-updates/"
            f"{report.json()['id']}/evidence/files",
            files={"file": ("eicar-test.pdf", BytesIO(content), "application/pdf")},
        )

        assert report.status_code == 201, report.text
        assert upload.status_code == 201, upload.text
        evidence = session.get(ActionItemEvidence, UUID(upload.json()["id"]))
        assert evidence is not None
        assert evidence.storage_key is not None
        assert evidence.sha256 is not None

        class EicarScanner(evidence_worker.clamd.ClamdNetworkSocket):
            def __init__(self) -> None:
                super().__init__()

            def instream(self, stream: BytesIO) -> dict[str, tuple[str, str | None]]:
                assert stream.read() == content
                return {"stream": ("FOUND", "Eicar-Test-Signature")}

            def version(self) -> str:
                return "ClamAV synthetic test scanner"

        assert evidence_worker.scan_one(
            session,
            EicarScanner(),
            evidence.id,
            evidence.storage_key,
            evidence.sha256,
        )
        client.cookies.clear()
        client.headers.clear()
        _login(client, users["secretariat"])
        verification = client.post(
            f"/api/v1/action-items/{created['id']}/completion-verifications",
            json={
                "expected_version": 1,
                "progress_update_id": report.json()["id"],
                "outcome": "VERIFIED",
            },
        )
        download = client.get(f"/api/v1/action-items/{created['id']}/evidence/{evidence.id}")

    latest_scan = session.scalar(
        select(ActionItemEvidenceScan)
        .where(ActionItemEvidenceScan.evidence_id == evidence.id)
        .order_by(ActionItemEvidenceScan.event_number.desc())
        .limit(1)
    )
    task = session.get(ActionItem, UUID(created["id"]))
    assert latest_scan is not None
    assert latest_scan.scan_status == "REJECTED"
    assert verification.status_code == 409
    assert download.status_code == 423
    assert task is not None
    assert task.official_status == "BELUM_DIMULAI"
    assert task.version == 1
    assert (
        session.scalar(
            select(CompletionVerification).where(CompletionVerification.action_item_id == task.id)
        )
        is None
    )
    assert [
        row.new_status
        for row in session.scalars(
            select(ActionItemStatusHistory)
            .where(ActionItemStatusHistory.action_item_id == task.id)
            .order_by(ActionItemStatusHistory.event_number)
        )
    ] == ["BELUM_DIMULAI"]
    get_settings.cache_clear()
