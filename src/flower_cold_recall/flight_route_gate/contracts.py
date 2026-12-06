"""Explicit data contracts for M3 cold-chain air freight route suspension arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ACTION_SUSPEND = "SUSPEND"
ACTION_RESUME = "RESUME"
ACTION_DELAY_CAP = "DELAY_CAP"
ACTION_ALLOW_CHARTER = "ALLOW_CHARTER"
ACTION_OPEN = "OPEN"

ACTION_SEVERITY_ORDER: dict[str, int] = {
    ACTION_SUSPEND: 30,
    ACTION_RESUME: 25,
    ACTION_DELAY_CAP: 20,
    ACTION_ALLOW_CHARTER: 10,
    ACTION_OPEN: 0,
}

RULE_STATUS_ACTIVE = "ACTIVE"
RULE_STATUS_WITHDRAWN = "WITHDRAWN"

COMMAND_UPSERT_RULE = "UPSERT_RULE"
COMMAND_WITHDRAW_RULE = "WITHDRAW_RULE"
COMMAND_CLEAR_RULES = "CLEAR_RULES"
COMMAND_BATCH_UPSERT = "BATCH_UPSERT"

REJECT_STALE_VERSION = "STALE_VERSION_CONFLICT"
REJECT_RULE_NOT_FOUND = "RULE_NOT_FOUND"


@dataclass(frozen=True)
class FlightSuspensionRule:
    rule_id: str
    origin_hub: str
    dest_hub: str
    action: str
    priority: int
    effective_from: str
    effective_to: str
    reason_code: str
    reason_detail: str
    max_cartons_override: int | None = None
    schedule_version: str = "default-schedule"
    command_seq: int = 0
    issued_at: str = ""
    status: str = RULE_STATUS_ACTIVE

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        default_schedule_version: str = "default-schedule",
    ) -> "FlightSuspensionRule":
        action = str(raw["action"]).upper()
        if action not in ACTION_SEVERITY_ORDER or action == ACTION_OPEN:
            raise ValueError(f"Unsupported flight rule action: {action}")
        override_val = raw.get("max_cartons_override")
        status = str(raw.get("status", RULE_STATUS_ACTIVE)).upper()
        if status not in (RULE_STATUS_ACTIVE, RULE_STATUS_WITHDRAWN):
            raise ValueError(f"Unsupported flight rule status: {status}")
        return cls(
            rule_id=str(raw["rule_id"]),
            origin_hub=str(raw["origin_hub"]).upper(),
            dest_hub=str(raw["dest_hub"]).upper(),
            action=action,
            priority=int(raw["priority"]),
            effective_from=str(raw["effective_from"]),
            effective_to=str(raw["effective_to"]),
            reason_code=str(raw["reason_code"]),
            reason_detail=str(raw.get("reason_detail", "")),
            max_cartons_override=int(override_val) if override_val is not None else None,
            schedule_version=str(raw.get("schedule_version", default_schedule_version)),
            command_seq=int(raw.get("command_seq", 0) or 0),
            issued_at=str(raw.get("issued_at", "") or ""),
            status=status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "action": self.action,
            "priority": self.priority,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "max_cartons_override": self.max_cartons_override,
            "schedule_version": self.schedule_version,
            "command_seq": self.command_seq,
            "issued_at": self.issued_at,
            "status": self.status,
        }


@dataclass(frozen=True)
class RouteCommand:
    """Version-guarded route mutation command (改令/撤令) with optimistic concurrency."""

    command_type: str
    rule: FlightSuspensionRule | None = None
    rule_id: str | None = None
    expected_fingerprint: str | None = None
    issued_at: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RouteCommand":
        command_type = str(raw["command_type"]).upper()
        if command_type not in (COMMAND_UPSERT_RULE, COMMAND_WITHDRAW_RULE):
            raise ValueError(f"Unsupported route command_type: {command_type}")
        rule = (
            FlightSuspensionRule.from_dict(raw["rule"])
            if raw.get("rule") is not None
            else None
        )
        rule_id = raw.get("rule_id")
        if command_type == COMMAND_UPSERT_RULE and rule is None:
            raise ValueError("UPSERT_RULE command requires a rule payload")
        if command_type == COMMAND_WITHDRAW_RULE and not (rule_id or rule):
            raise ValueError("WITHDRAW_RULE command requires rule_id")
        expected = raw.get("expected_fingerprint")
        return cls(
            command_type=command_type,
            rule=rule,
            rule_id=str(rule_id) if rule_id is not None else (rule.rule_id if rule else None),
            expected_fingerprint=str(expected) if expected is not None else None,
            issued_at=str(raw.get("issued_at", "") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_type": self.command_type,
            "rule": self.rule.to_dict() if self.rule is not None else None,
            "rule_id": self.rule_id,
            "expected_fingerprint": self.expected_fingerprint,
            "issued_at": self.issued_at,
        }


@dataclass(frozen=True)
class RouteCommandResult:
    change_id: int
    command_type: str
    rule_id: str
    accepted: bool
    reject_reason: str | None
    previous_fingerprint: str
    resulting_fingerprint: str
    command_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "command_type": self.command_type,
            "rule_id": self.rule_id,
            "accepted": self.accepted,
            "reject_reason": self.reject_reason,
            "previous_fingerprint": self.previous_fingerprint,
            "resulting_fingerprint": self.resulting_fingerprint,
            "command_seq": self.command_seq,
        }


@dataclass(frozen=True)
class RouteChangeRecord:
    """Append-only audit record for every route command, applied or rejected."""

    change_id: int
    command_type: str
    rule_id: str
    payload_json: str
    expected_fingerprint: str | None
    applied: bool
    reject_reason: str | None
    previous_fingerprint: str
    resulting_fingerprint: str
    command_seq: int
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "command_type": self.command_type,
            "rule_id": self.rule_id,
            "payload_json": self.payload_json,
            "expected_fingerprint": self.expected_fingerprint,
            "applied": self.applied,
            "reject_reason": self.reject_reason,
            "previous_fingerprint": self.previous_fingerprint,
            "resulting_fingerprint": self.resulting_fingerprint,
            "command_seq": self.command_seq,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class RouteRuleConflict:
    origin_hub: str
    dest_hub: str
    as_of_ts: str
    winning_rule_id: str
    winning_action: str
    winning_priority: int
    shadowed_rule_ids: tuple[str, ...]
    conflict_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "as_of_ts": self.as_of_ts,
            "winning_rule_id": self.winning_rule_id,
            "winning_action": self.winning_action,
            "winning_priority": self.winning_priority,
            "shadowed_rule_ids": list(self.shadowed_rule_ids),
            "conflict_note": self.conflict_note,
        }


@dataclass(frozen=True)
class FlightRouteDecision:
    origin_hub: str
    dest_hub: str
    as_of_ts: str
    action: str
    deliverable: bool
    winning_rule_id: str | None
    reason_code: str
    reason_detail: str
    max_cartons_override: int | None
    matched_rule_ids: tuple[str, ...]
    conflict_report: RouteRuleConflict | None
    route_fingerprint: str
    bound_embargo_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "as_of_ts": self.as_of_ts,
            "action": self.action,
            "deliverable": self.deliverable,
            "winning_rule_id": self.winning_rule_id,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "max_cartons_override": self.max_cartons_override,
            "matched_rule_ids": list(self.matched_rule_ids),
            "conflict_report": (
                self.conflict_report.to_dict() if self.conflict_report is not None else None
            ),
            "route_fingerprint": self.route_fingerprint,
            "bound_embargo_fingerprint": self.bound_embargo_fingerprint,
        }


@dataclass(frozen=True)
class RouteSnapshotEvaluation:
    """Consistent single-snapshot route judgments shared by one sourcing run."""

    as_of_ts: str
    route_fingerprint: str
    bound_embargo_fingerprint: str
    decisions: tuple[FlightRouteDecision, ...]

    def decision_map(self) -> dict[tuple[str, str], FlightRouteDecision]:
        return {(d.origin_hub, d.dest_hub): d for d in self.decisions}

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_ts": self.as_of_ts,
            "route_fingerprint": self.route_fingerprint,
            "bound_embargo_fingerprint": self.bound_embargo_fingerprint,
            "decisions": [d.to_dict() for d in self.decisions],
        }
