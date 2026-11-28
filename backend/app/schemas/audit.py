"""Validated internal audit event payloads."""

from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator


class AuditEventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_user_id: UUID | None
    actor_roles: list[str]
    actor_type: Literal["USER", "SYSTEM"] = "USER"
    action: Literal[
        "meeting.status_changed",
        "meeting.metadata_updated",
        "meeting.agenda_changed",
        "meeting.participant_changed",
        "meeting.notetaker_handover_requested",
        "meeting.notetaker_handover_approved",
        "minutes.revised",
        "decision_brief.saved",
        "decision_brief.submitted",
        "decision_brief.withdrawn",
        "decision_brief.approved",
        "decision_brief.rejected",
        "disposition.created",
        "action_item.created",
        "action_item.assignment_changed",
        "action_item.status_changed",
        "action_item.updated",
        "action_item.deleted",
        "user.created",
        "user.updated",
        "user.deactivated",
        "user.reactivated",
        "user.password_reset",
        "user.password_changed",
        "user.password_recovered",
        "user.provisioned",
    ]
    object_type: Literal["meeting", "decision_brief_version", "disposition", "action_item", "user"]
    object_id: UUID
    result: Literal["SUCCEEDED", "DENIED"]
    correlation_id: UUID | None = None
    before_values: Mapping[str, str | None] | None = None
    after_values: Mapping[str, str | None] | None = None

    @model_validator(mode="after")
    def enforce_event_payload_allowlist(self) -> "AuditEventCreate":
        if self.actor_type == "USER" and self.actor_user_id is None:
            raise ValueError("User audit events require an actor")
        if self.actor_type == "SYSTEM" and self.actor_user_id is not None:
            raise ValueError("System audit events cannot reference a user actor")
        if self.actor_type == "SYSTEM" and self.actor_roles:
            raise ValueError("System audit events cannot claim user roles")

        if self.action.startswith("user."):
            if self.object_type != "user" or self.result != "SUCCEEDED":
                raise ValueError("User account events must reference a successful user change")
            if self.action in {"user.created", "user.provisioned"}:
                if (
                    self.before_values is not None
                    or self.after_values is None
                    or not {"email", "full_name", "role_code"} <= set(self.after_values)
                    or set(self.after_values) - {"email", "full_name", "job_title", "role_code"}
                ):
                    raise ValueError("User creation event payload does not match the allowlist")
                if self.action == "user.provisioned" and self.actor_type != "SYSTEM":
                    raise ValueError("Initial user provisioning events must use the system actor")
                if self.action == "user.created" and self.actor_type != "USER":
                    raise ValueError("Admin-created user events require a user actor")
                return self
            if self.action == "user.updated":
                allowed_fields = {"email", "full_name", "job_title", "role_code"}
                if (
                    self.before_values is None
                    or self.after_values is None
                    or not self.before_values
                    or set(self.before_values) != set(self.after_values)
                    or not set(self.before_values) <= allowed_fields
                ):
                    raise ValueError("User update event payload does not match the allowlist")
                return self
            if self.action in {"user.deactivated", "user.reactivated"}:
                expected_values = (
                    {"is_active": "true"}
                    if self.action == "user.reactivated"
                    else {"is_active": "false"}
                )
                expected_before = (
                    {"is_active": "false"}
                    if self.action == "user.reactivated"
                    else {"is_active": "true"}
                )
                if self.before_values != expected_before or self.after_values != expected_values:
                    raise ValueError("User activation event payload does not match the allowlist")
                return self
            if self.action == "user.password_recovered":
                reason = self.after_values.get("reason") if self.after_values is not None else None
                if (
                    self.actor_type != "SYSTEM"
                    or self.before_values is None
                    or set(self.before_values) != {"must_change_password"}
                    or self.before_values["must_change_password"] not in {"true", "false"}
                    or self.after_values is None
                    or set(self.after_values) != {"must_change_password", "reason"}
                    or self.after_values["must_change_password"] != "true"
                    or reason is None
                    or not reason.strip()
                    or len(reason) > 500
                    or any(ord(character) < 32 for character in reason)
                ):
                    raise ValueError("User password recovery event payload is invalid")
                return self
            expected_password_state = "false" if self.action == "user.password_changed" else "true"
            if self.before_values is not None or self.after_values != {
                "must_change_password": expected_password_state
            }:
                raise ValueError("User password event payload does not match the allowlist")
            if self.action == "user.password_reset" and self.actor_type != "USER":
                raise ValueError("Password reset events require a user actor")
            if self.action == "user.password_changed" and self.actor_type != "USER":
                raise ValueError("Password change events require a user actor")
            return self

        if self.action == "meeting.status_changed":
            if self.object_type != "meeting":
                raise ValueError("Meeting status events must reference meetings")
            for values in (self.before_values, self.after_values):
                if values is not None and not set(values) <= {"status"}:
                    raise ValueError("Meeting status event payload contains unsupported fields")
            return self

        if self.action == "minutes.revised":
            if self.object_type != "meeting" or self.result != "SUCCEEDED":
                raise ValueError("Minutes revision events must reference a successful meeting save")
            if self.after_values is None or set(self.after_values) != {
                "revision_id",
                "revision_number",
                "format_version",
                "decision_count",
            }:
                raise ValueError("Minutes revision event payload does not match the allowlist")
            if self.before_values is not None and set(self.before_values) != {
                "revision_id",
                "revision_number",
            }:
                raise ValueError("Minutes revision before-values do not match the allowlist")
            if (
                self.after_values["revision_number"] is None
                or not str(self.after_values["revision_number"]).isdigit()
            ):
                raise ValueError("Minutes revision number must be numeric")
            if self.after_values["format_version"] not in {"1", "2"}:
                raise ValueError("Minutes format version must be supported")
            if (
                self.after_values["decision_count"] is None
                or not str(self.after_values["decision_count"]).isdigit()
            ):
                raise ValueError("Minutes decision count must be numeric")
            return self

        if self.action == "meeting.metadata_updated":
            allowed_fields = {
                "meeting_number",
                "title",
                "meeting_type",
                "meeting_date",
                "start_time",
                "end_time",
                "location",
                "chairperson_id",
                "notetaker_id",
            }
            if self.object_type != "meeting" or self.result != "SUCCEEDED":
                raise ValueError("Meeting metadata events must record successful meeting changes")
            if (
                self.before_values is None
                or self.after_values is None
                or not self.before_values
                or set(self.before_values) != set(self.after_values)
                or not set(self.before_values) <= allowed_fields
            ):
                raise ValueError("Meeting metadata event payload does not match the allowlist")
            return self

        if self.action == "meeting.agenda_changed":
            return self._validate_meeting_child_event(
                allowed_fields={
                    "agenda_id",
                    "operation",
                    "agenda_number",
                    "title",
                    "lead_user_id",
                    "pic_suggestion",
                    "supporting_pic_suggestion",
                    "duration_minutes",
                    "sort_order",
                    "changed_fields",
                }
            )

        if self.action == "meeting.participant_changed":
            return self._validate_meeting_child_event(
                allowed_fields={
                    "participant_user_id",
                    "external_participant_id",
                    "participant_type",
                    "operation",
                    "attendance_status",
                    "participant_title",
                    "changed_fields",
                }
            )

        if self.action in {
            "meeting.notetaker_handover_requested",
            "meeting.notetaker_handover_approved",
        }:
            allowed_fields = {
                "handover_id",
                "from_notetaker_id",
                "to_notetaker_id",
                "status",
            }
            if self.object_type != "meeting" or self.result != "SUCCEEDED":
                raise ValueError("Notetaker handover events must reference a meeting")
            if (
                self.after_values is None
                or not self.after_values
                or not set(self.after_values) <= allowed_fields
                or (
                    self.before_values is not None and not set(self.before_values) <= allowed_fields
                )
            ):
                raise ValueError("Notetaker handover event payload does not match the allowlist")
            return self

        if self.action in {
            "decision_brief.saved",
            "decision_brief.submitted",
            "decision_brief.withdrawn",
            "decision_brief.approved",
            "decision_brief.rejected",
        }:
            if self.object_type != "decision_brief_version" or self.result != "SUCCEEDED":
                raise ValueError("Decision Brief workflow events must reference a version")
            if self.action == "decision_brief.saved":
                if (
                    self.before_values is not None
                    or self.after_values is None
                    or set(self.after_values)
                    != {
                        "meeting_id",
                        "source_minutes_revision_id",
                        "version_number",
                        "decision_count",
                    }
                ):
                    raise ValueError("Decision Brief save payload does not match the allowlist")
                for field in ("version_number", "decision_count"):
                    value = self.after_values[field]
                    if value is None or not value.isdigit():
                        raise ValueError(f"Decision Brief {field} must be numeric")
                return self
            if (
                self.before_values is None
                or set(self.before_values) != {"state"}
                or self.after_values is None
                or set(self.after_values) != {"state", "meeting_id", "version_number"}
            ):
                raise ValueError("Decision Brief workflow payload does not match the allowlist")
            return self

        if self.action == "action_item.assignment_changed":
            if self.object_type != "action_item" or self.result != "SUCCEEDED":
                raise ValueError("Action Item assignment events must record successful changes")
            if self.after_values is None:
                raise ValueError("Action Item assignment events require after-values")

            operation = self.after_values.get("operation")
            assignment_fields = {
                "assignment_id",
                "assignee_user_id",
                "assignment_role",
                "pic_origin_unit_id",
            }
            optional_assignment_fields = {"assignee_display_name"}
            allowed_fields = (
                assignment_fields | optional_assignment_fields | {"operation", "ended_by_user_id"}
            )
            if not set(self.after_values) <= allowed_fields or operation not in {
                "ASSIGNED",
                "REPLACED",
                "ENDED",
            }:
                raise ValueError("Action Item assignment payload contains unsupported fields")

            if operation == "ASSIGNED":
                if (
                    self.before_values is not None
                    or not assignment_fields | {"operation"} <= set(self.after_values)
                    or set(self.after_values)
                    - (assignment_fields | optional_assignment_fields | {"operation"})
                ):
                    raise ValueError("Assignment creation payload does not match the allowlist")
                return self

            if (
                self.before_values is None
                or not assignment_fields <= set(self.before_values)
                or set(self.before_values) - (assignment_fields | optional_assignment_fields)
            ):
                raise ValueError("Assignment change payload does not match the allowlist")
            if operation == "REPLACED":
                if not assignment_fields | {"operation"} <= set(self.after_values) or set(
                    self.after_values
                ) - (assignment_fields | optional_assignment_fields | {"operation"}):
                    raise ValueError("Assignment replacement payload does not match the allowlist")
            elif set(self.after_values) != {
                "operation",
                "assignment_id",
                "ended_by_user_id",
            }:
                raise ValueError("Assignment end payload does not match the allowlist")
            return self

        if self.action == "action_item.status_changed":
            if self.object_type != "action_item" or self.result != "SUCCEEDED":
                raise ValueError("Action Item status events must record successful changes")
            if (
                self.before_values is None
                or set(self.before_values) != {"official_status"}
                or self.after_values is None
                or not {"official_status"} <= set(self.after_values)
                or not set(self.after_values) <= {"official_status", "verification_id"}
            ):
                raise ValueError("Action Item status payload does not match the allowlist")
            return self

        if self.action == "action_item.created":
            if self.object_type != "action_item" or self.result != "SUCCEEDED":
                raise ValueError("Action Item events must record successful task creation")
            if self.before_values is not None or self.after_values is None:
                raise ValueError("Action Item creation requires an after-value snapshot only")
            required_fields = {"source_minutes_revision_id", "source_decision_id"}
            allowed_fields = required_fields | {"disposition_id"}
            if (
                not required_fields <= set(self.after_values)
                or not set(self.after_values) <= allowed_fields
            ):
                raise ValueError("Action Item event payload does not match the allowlist")
            return self

        if self.action in {"action_item.updated", "action_item.deleted"}:
            if self.object_type != "action_item" or self.result != "SUCCEEDED":
                raise ValueError("Action Item edit events must record successful task changes")
            if (
                self.before_values is not None
                or self.after_values is None
                or set(self.after_values) != {"changed_fields"}
            ):
                raise ValueError("Action Item edit event payload does not match the allowlist")
            changed_fields = self.after_values["changed_fields"]
            allowed_fields = (
                {"title", "description", "output_expected", "due_date", "priority"}
                if self.action == "action_item.updated"
                else {"deleted_at"}
            )
            if (
                changed_fields is None
                or not changed_fields
                or not set(changed_fields.split(",")).issubset(allowed_fields)
            ):
                raise ValueError("Action Item changed fields are not allowlisted")
            return self

        if self.object_type != "disposition" or self.result != "SUCCEEDED":
            raise ValueError("Disposition events must record successful disposition creation")
        if self.before_values is not None or self.after_values is None:
            raise ValueError("Disposition creation requires an after-value snapshot only")
        if set(self.after_values) != {
            "source_minutes_revision_id",
            "source_decision_id",
            "target_count",
            "target_types",
        }:
            raise ValueError("Disposition event payload does not match the allowlist")
        target_count = self.after_values["target_count"]
        if target_count is None or not target_count.isdigit():
            raise ValueError("Disposition target count must be numeric")
        return self

    def _validate_meeting_child_event(self, *, allowed_fields: set[str]) -> "AuditEventCreate":
        if self.object_type != "meeting" or self.result != "SUCCEEDED":
            raise ValueError("Meeting child events must record successful meeting changes")
        for values in (self.before_values, self.after_values):
            if values is not None and (not values or not set(values) <= allowed_fields):
                raise ValueError("Meeting child event payload does not match the allowlist")
        if self.before_values is None and self.after_values is None:
            raise ValueError("Meeting child event requires an allowlisted snapshot")
        return self
