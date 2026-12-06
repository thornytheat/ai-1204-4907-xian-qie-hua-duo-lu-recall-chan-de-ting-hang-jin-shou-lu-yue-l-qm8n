"""M3 flight_route_gate public facade."""

from __future__ import annotations

from .contracts import (
    ACTION_ALLOW_CHARTER,
    ACTION_DELAY_CAP,
    ACTION_OPEN,
    ACTION_RESUME,
    ACTION_SEVERITY_ORDER,
    ACTION_SUSPEND,
    COMMAND_UPSERT_RULE,
    COMMAND_WITHDRAW_RULE,
    REJECT_RULE_NOT_FOUND,
    REJECT_STALE_VERSION,
    RULE_STATUS_ACTIVE,
    RULE_STATUS_WITHDRAWN,
    FlightRouteDecision,
    FlightSuspensionRule,
    RouteChangeRecord,
    RouteCommand,
    RouteCommandResult,
    RouteRuleConflict,
    RouteSnapshotEvaluation,
)
from .service import FlightRouteGateService

__all__ = [
    "ACTION_ALLOW_CHARTER",
    "ACTION_DELAY_CAP",
    "ACTION_OPEN",
    "ACTION_RESUME",
    "ACTION_SEVERITY_ORDER",
    "ACTION_SUSPEND",
    "COMMAND_UPSERT_RULE",
    "COMMAND_WITHDRAW_RULE",
    "REJECT_RULE_NOT_FOUND",
    "REJECT_STALE_VERSION",
    "RULE_STATUS_ACTIVE",
    "RULE_STATUS_WITHDRAWN",
    "FlightRouteDecision",
    "FlightRouteGateService",
    "FlightSuspensionRule",
    "RouteChangeRecord",
    "RouteCommand",
    "RouteCommandResult",
    "RouteRuleConflict",
    "RouteSnapshotEvaluation",
]
