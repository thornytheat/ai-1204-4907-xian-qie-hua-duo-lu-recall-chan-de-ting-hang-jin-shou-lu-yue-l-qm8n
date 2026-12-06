"""Public service facade for M3 flight_route_gate."""

from __future__ import annotations

from typing import Any, Sequence

from ..core.coldchain_db import ColdChainDatabase, parse_iso_utc_epoch
from ..vase_life_embargo.contracts import EmbargoSnapshotSummary
from .contracts import (
    COMMAND_UPSERT_RULE,
    COMMAND_WITHDRAW_RULE,
    FlightRouteDecision,
    FlightSuspensionRule,
    RouteChangeRecord,
    RouteCommand,
    RouteCommandResult,
    RouteSnapshotEvaluation,
)
from .route_arbiter import (
    FlightRouteRuleStore,
    arbitrate_matching_rules,
    is_in_half_open_window,
)


class FlightRouteGateService:
    """Enforces origin-to-destination cold-chain air freight suspension and delay rules."""

    def __init__(self, db: ColdChainDatabase) -> None:
        self._store = FlightRouteRuleStore(db)

    def bind_embargo_snapshot(
        self,
        schedule_version: str,
        embargo_snapshot: EmbargoSnapshotSummary,
    ) -> str:
        self._store.bind_schedule(
            schedule_version=schedule_version,
            embargo_fingerprint=embargo_snapshot.embargo_fingerprint,
        )
        return self._store.compute_route_fingerprint()

    def sync_embargo_fingerprint(self, embargo_fingerprint: str) -> str:
        schedule_ver, _ = self._store.get_binding()
        self._store.bind_schedule(
            schedule_version=schedule_ver,
            embargo_fingerprint=embargo_fingerprint,
        )
        return self._store.compute_route_fingerprint()

    def load_rules(
        self,
        rules_payload: Sequence[dict[str, Any]],
        schedule_version: str = "default-schedule",
        embargo_fingerprint: str | None = None,
    ) -> str:
        rules = [
            FlightSuspensionRule.from_dict(item, default_schedule_version=schedule_version)
            for item in rules_payload
        ]
        _, current_embargo = self._store.get_binding()
        self._store.bind_schedule(
            schedule_version=schedule_version,
            embargo_fingerprint=(
                embargo_fingerprint if embargo_fingerprint is not None else current_embargo
            ),
        )
        return self._store.upsert_rules(rules)

    def upsert_rule(self, rule: FlightSuspensionRule) -> str:
        return self._store.upsert_rules([rule])

    # ------------------------------------------------------------------
    # version-guarded commands (改令/撤令) with append-only change log
    # ------------------------------------------------------------------
    def apply_command(self, command: RouteCommand) -> RouteCommandResult:
        return self._store.apply_command(command)

    def apply_commands(self, commands: Sequence[RouteCommand]) -> list[RouteCommandResult]:
        return [self._store.apply_command(cmd) for cmd in commands]

    def upsert_rule_guarded(
        self,
        rule: FlightSuspensionRule,
        *,
        expected_fingerprint: str | None = None,
        issued_at: str = "",
    ) -> RouteCommandResult:
        return self._store.apply_command(
            RouteCommand(
                command_type=COMMAND_UPSERT_RULE,
                rule=rule,
                rule_id=rule.rule_id,
                expected_fingerprint=expected_fingerprint,
                issued_at=issued_at,
            )
        )

    def withdraw_rule(
        self,
        rule_id: str,
        *,
        expected_fingerprint: str | None = None,
    ) -> RouteCommandResult:
        return self._store.apply_command(
            RouteCommand(
                command_type=COMMAND_WITHDRAW_RULE,
                rule_id=rule_id,
                expected_fingerprint=expected_fingerprint,
            )
        )

    def list_change_log(self, rule_id: str | None = None) -> list[RouteChangeRecord]:
        return self._store.list_change_log(rule_id=rule_id)

    # ------------------------------------------------------------------
    # evaluation
    # ------------------------------------------------------------------
    def evaluate_route(
        self,
        origin_hub: str,
        dest_hub: str,
        as_of_ts: str,
    ) -> FlightRouteDecision:
        rules = self._store.list_rules(origin_hub=origin_hub, dest_hub=dest_hub)
        _, bound_embargo_fp = self._store.get_binding()
        route_fp = self._store.compute_route_fingerprint()
        return arbitrate_matching_rules(
            origin_hub=origin_hub,
            dest_hub=dest_hub,
            as_of_ts=as_of_ts,
            rules=rules,
            route_fingerprint=route_fp,
            bound_embargo_fingerprint=bound_embargo_fp,
        )

    def evaluate_routes_snapshot(
        self,
        pairs: Sequence[tuple[str, str]],
        as_of_ts: str,
    ) -> RouteSnapshotEvaluation:
        """Evaluate all route pairs against one consistent persisted route state."""
        route_fp, embargo_fp, rules_by_pair = self._store.read_snapshot(pairs)
        decisions = tuple(
            arbitrate_matching_rules(
                origin_hub=origin,
                dest_hub=dest,
                as_of_ts=as_of_ts,
                rules=rules_by_pair[(origin, dest)],
                route_fingerprint=route_fp,
                bound_embargo_fingerprint=embargo_fp,
            )
            for (origin, dest) in sorted(rules_by_pair.keys())
        )
        return RouteSnapshotEvaluation(
            as_of_ts=as_of_ts,
            route_fingerprint=route_fp,
            bound_embargo_fingerprint=embargo_fp,
            decisions=decisions,
        )

    def audit_boundary_timestamps(
        self,
        origin_hub: str,
        dest_hub: str,
        timestamps: Sequence[str],
    ) -> dict[str, list[str]]:
        """Return exact matching rule IDs for each probe timestamp under [start, end) semantics."""
        rules = self._store.list_rules(origin_hub=origin_hub, dest_hub=dest_hub)
        result: dict[str, list[str]] = {}
        for ts in timestamps:
            ts_ep = parse_iso_utc_epoch(ts)
            hits = [
                r.rule_id
                for r in rules
                if is_in_half_open_window(
                    ts_ep,
                    parse_iso_utc_epoch(r.effective_from),
                    parse_iso_utc_epoch(r.effective_to),
                )
            ]
            result[ts] = sorted(hits)
        return result

    def list_rules(
        self,
        origin_hub: str | None = None,
        dest_hub: str | None = None,
        *,
        include_withdrawn: bool = False,
    ) -> list[FlightSuspensionRule]:
        return self._store.list_rules(
            origin_hub=origin_hub,
            dest_hub=dest_hub,
            include_withdrawn=include_withdrawn,
        )

    def active_fingerprint(self) -> str:
        return self._store.compute_route_fingerprint()

    def clear_rules(self) -> str:
        return self._store.clear_rules()
