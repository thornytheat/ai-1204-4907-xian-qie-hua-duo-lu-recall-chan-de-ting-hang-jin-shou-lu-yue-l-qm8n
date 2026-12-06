"""Unit tests for M3 flight_route_gate including  and  guards."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from flower_cold_recall.core import ColdChainDatabase
from flower_cold_recall.flight_route_gate import (
    ACTION_ALLOW_CHARTER,
    ACTION_DELAY_CAP,
    ACTION_RESUME,
    ACTION_SUSPEND,
    COMMAND_UPSERT_RULE,
    REJECT_RULE_NOT_FOUND,
    REJECT_STALE_VERSION,
    RULE_STATUS_WITHDRAWN,
    FlightRouteGateService,
    FlightSuspensionRule,
    RouteCommand,
)


class TestFlightRouteGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fcr_m3_")
        self.db_path = Path(self._tmp.name) / "routes.sqlite3"
        self.db = ColdChainDatabase(self.db_path)
        self.service = FlightRouteGateService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_rule_priority_order_invariance_and_conflict_report(self) -> None:
        """shuffling concurrent rule insertion order yields identical winner and conflict trace."""
        rules_payload = [
            {
                "rule_id": "R-CHARTER-LOW",
                "origin_hub": "KMG",
                "dest_hub": "SHA",
                "action": ACTION_ALLOW_CHARTER,
                "priority": 75,
                "effective_from": "2026-12-04T06:00:00Z",
                "effective_to": "2026-12-04T12:00:00Z",
                "reason_code": "CHARTER_REQ",
                "reason_detail": "鲜花包机申请",
            },
            {
                "rule_id": "R-SUSPEND-HIGH",
                "origin_hub": "KMG",
                "dest_hub": "SHA",
                "action": ACTION_SUSPEND,
                "priority": 100,
                "effective_from": "2026-12-04T06:00:00Z",
                "effective_to": "2026-12-04T12:00:00Z",
                "reason_code": "AIRPORT_FOG_STOP",
                "reason_detail": "大雾全线停航",
                "max_cartons_override": 0,
            },
            {
                "rule_id": "R-DELAY-MID",
                "origin_hub": "KMG",
                "dest_hub": "SHA",
                "action": ACTION_DELAY_CAP,
                "priority": 85,
                "effective_from": "2026-12-04T06:00:00Z",
                "effective_to": "2026-12-04T12:00:00Z",
                "reason_code": "DEICE_DELAY",
                "reason_detail": "除冰延误",
                "max_cartons_override": 5,
            },
        ]

        self.service.load_rules(rules_payload, schedule_version="sched-a")
        dec_forward = self.service.evaluate_route("KMG", "SHA", "2026-12-04T09:00:00Z")

        self.service.clear_rules()
        self.service.load_rules(list(reversed(rules_payload)), schedule_version="sched-a")
        dec_reversed = self.service.evaluate_route("KMG", "SHA", "2026-12-04T09:00:00Z")

        self.assertEqual(dec_forward.winning_rule_id, "R-SUSPEND-HIGH")
        self.assertEqual(dec_reversed.winning_rule_id, "R-SUSPEND-HIGH")
        self.assertFalse(dec_forward.deliverable)
        self.assertEqual(dec_forward.matched_rule_ids, dec_reversed.matched_rule_ids)
        self.assertIsNotNone(dec_forward.conflict_report)
        assert dec_forward.conflict_report is not None
        self.assertEqual(
            dec_forward.conflict_report.shadowed_rule_ids,
            ("R-DELAY-MID", "R-CHARTER-LOW"),
        )

    def test_equal_priority_severity_tiebreaker_prefers_suspend(self) -> None:
        self.service.load_rules(
            [
                {
                    "rule_id": "R-A-CHARTER",
                    "origin_hub": "KMG",
                    "dest_hub": "PEK",
                    "action": ACTION_ALLOW_CHARTER,
                    "priority": 90,
                    "effective_from": "2026-12-04T06:00:00Z",
                    "effective_to": "2026-12-04T12:00:00Z",
                    "reason_code": "CHARTER",
                },
                {
                    "rule_id": "R-Z-SUSPEND",
                    "origin_hub": "KMG",
                    "dest_hub": "PEK",
                    "action": ACTION_SUSPEND,
                    "priority": 90,
                    "effective_from": "2026-12-04T06:00:00Z",
                    "effective_to": "2026-12-04T12:00:00Z",
                    "reason_code": "SAFETY_STOP",
                },
            ]
        )
        dec = self.service.evaluate_route("KMG", "PEK", "2026-12-04T07:00:00Z")
        self.assertEqual(dec.action, ACTION_SUSPEND)
        self.assertEqual(dec.winning_rule_id, "R-Z-SUSPEND")

    def test_half_open_window_boundary_exact_partition(self) -> None:
        """adjacent [06:00, 12:00) and [12:00, 18:00) partition 12:00:00Z with zero double-count."""
        self.service.load_rules(
            [
                {
                    "rule_id": "WIN-MORNING",
                    "origin_hub": "KMG",
                    "dest_hub": "SHA",
                    "action": ACTION_SUSPEND,
                    "priority": 100,
                    "effective_from": "2026-12-04T06:00:00Z",
                    "effective_to": "2026-12-04T12:00:00Z",
                    "reason_code": "MORNING_FOG",
                },
                {
                    "rule_id": "WIN-AFTERNOON",
                    "origin_hub": "KMG",
                    "dest_hub": "SHA",
                    "action": ACTION_DELAY_CAP,
                    "priority": 60,
                    "effective_from": "2026-12-04T12:00:00Z",
                    "effective_to": "2026-12-04T18:00:00Z",
                    "reason_code": "AFTERNOON_CAP",
                    "max_cartons_override": 6,
                },
            ]
        )
        audit = self.service.audit_boundary_timestamps(
            "KMG",
            "SHA",
            [
                "2026-12-04T05:59:59Z",
                "2026-12-04T06:00:00Z",
                "2026-12-04T11:59:59Z",
                "2026-12-04T12:00:00Z",
                "2026-12-04T20:00:00+08:00",  # equals 12:00:00Z
                "2026-12-04T18:00:00Z",
            ],
        )
        self.assertEqual(audit["2026-12-04T05:59:59Z"], [])
        self.assertEqual(audit["2026-12-04T06:00:00Z"], ["WIN-MORNING"])
        self.assertEqual(audit["2026-12-04T11:59:59Z"], ["WIN-MORNING"])
        self.assertEqual(audit["2026-12-04T12:00:00Z"], ["WIN-AFTERNOON"])
        self.assertEqual(audit["2026-12-04T20:00:00+08:00"], ["WIN-AFTERNOON"])
        self.assertEqual(audit["2026-12-04T18:00:00Z"], [])

    def test_sqlite_wal_persistence_across_reopen(self) -> None:
        self.service.upsert_rule(
            FlightSuspensionRule(
                rule_id="R-PERSIST-01",
                origin_hub="DLU",
                dest_hub="SHA",
                action=ACTION_SUSPEND,
                priority=95,
                effective_from="2026-12-04T00:00:00Z",
                effective_to="2026-12-04T10:00:00Z",
                reason_code="FROST",
                reason_detail="高原霜冻",
            )
        )
        reopened = FlightRouteGateService(ColdChainDatabase(self.db_path))
        dec = reopened.evaluate_route("DLU", "SHA", "2026-12-04T04:00:00Z")
        self.assertEqual(dec.action, ACTION_SUSPEND)
        self.assertEqual(dec.winning_rule_id, "R-PERSIST-01")

    def test_route_fingerprint_updates_when_embargo_binding_changes(self) -> None:
        fp1 = self.service.sync_embargo_fingerprint("emb-fp-001")
        fp2 = self.service.sync_embargo_fingerprint("emb-fp-002")
        self.assertNotEqual(fp1, fp2)

    def test_invalid_window_or_open_route_behavior(self) -> None:
        with self.assertRaises(ValueError):
            self.service.upsert_rule(
                FlightSuspensionRule(
                    rule_id="R-BAD",
                    origin_hub="KMG",
                    dest_hub="CAN",
                    action=ACTION_SUSPEND,
                    priority=10,
                    effective_from="2026-12-04T12:00:00Z",
                    effective_to="2026-12-04T12:00:00Z",
                    reason_code="BAD",
                    reason_detail="zero length",
                )
            )
        open_dec = self.service.evaluate_route("CAN", "SZX", "2026-12-04T09:00:00Z")
        self.assertTrue(open_dec.deliverable)
        self.assertEqual(open_dec.action, "OPEN")


def _suspend_rule(
    rule_id: str,
    *,
    priority: int = 100,
    action: str = ACTION_SUSPEND,
    reason_code: str = "COLDCHAIN_AIR_SUSPENDED",
) -> FlightSuspensionRule:
    return FlightSuspensionRule(
        rule_id=rule_id,
        origin_hub="KMG",
        dest_hub="SHA",
        action=action,
        priority=priority,
        effective_from="2026-12-04T06:00:00Z",
        effective_to="2026-12-04T12:00:00Z",
        reason_code=reason_code,
        reason_detail="测试规则",
    )


class TestRouteCommandGate(unittest.TestCase):
    """Guards for resume takeover, version-guarded commands, and snapshot consistency."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fcr_m3_cmd_")
        self.db_path = Path(self._tmp.name) / "routes_cmd.sqlite3"
        self.db = ColdChainDatabase(self.db_path)
        self.service = FlightRouteGateService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resume_releases_route_immediately_by_taking_over_suspend_window(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        suspended = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertEqual(suspended.action, ACTION_SUSPEND)
        self.assertFalse(suspended.deliverable)

        result = self.service.upsert_rule_guarded(
            _suspend_rule("R-1", priority=100, action=ACTION_RESUME, reason_code="FOG_LIFTED"),
            expected_fingerprint=self.service.active_fingerprint(),
        )
        self.assertTrue(result.accepted)
        resumed = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertEqual(resumed.action, ACTION_RESUME)
        self.assertTrue(resumed.deliverable)
        self.assertEqual(resumed.winning_rule_id, "R-1")
        self.assertIn("S-1", resumed.matched_rule_ids)
        assert resumed.conflict_report is not None
        self.assertIn("takes over", resumed.conflict_report.conflict_note)
        self.assertIn("S-1", resumed.conflict_report.shadowed_rule_ids)

    def test_late_arriving_suspend_re_overrides_earlier_resume(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        self.service.upsert_rule_guarded(
            _suspend_rule("R-1", action=ACTION_RESUME, reason_code="FOG_LIFTED")
        )
        resumed = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertTrue(resumed.deliverable)

        # A suspend command issued after the resume wins the same window again.
        self.service.upsert_rule_guarded(_suspend_rule("S-2", reason_code="SECOND_FOG"))
        decision = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertEqual(decision.action, ACTION_SUSPEND)
        self.assertFalse(decision.deliverable)
        # Equal-priority suspends still resolve by (priority, severity, rule_id).
        self.assertEqual(decision.winning_rule_id, "S-1")
        self.assertIn("S-2", decision.matched_rule_ids)
        assert decision.conflict_report is not None
        self.assertIn("cannot take over", decision.conflict_report.conflict_note)
        self.assertIn("S-2", decision.conflict_report.conflict_note)

    def test_lower_priority_resume_cannot_take_over_higher_priority_suspend(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-HI", priority=100))
        self.service.upsert_rule_guarded(
            _suspend_rule("R-LOW", priority=90, action=ACTION_RESUME, reason_code="WEAK_RESUME")
        )
        decision = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertEqual(decision.action, ACTION_SUSPEND)
        self.assertFalse(decision.deliverable)
        self.assertEqual(decision.winning_rule_id, "S-HI")

    def test_stale_expected_fingerprint_rejected_without_overwriting_state(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        fp_v1 = self.service.active_fingerprint()

        # First concurrent command applies and rotates the fingerprint.
        first = self.service.upsert_rule_guarded(
            _suspend_rule("S-2", reason_code="SECOND_FOG"),
            expected_fingerprint=fp_v1,
        )
        self.assertTrue(first.accepted)
        self.assertNotEqual(self.service.active_fingerprint(), fp_v1)

        # Second concurrent command still carries the old version: must not apply.
        stale = self.service.upsert_rule_guarded(
            _suspend_rule("S-3", action=ACTION_RESUME, reason_code="STALE_REPLAY"),
            expected_fingerprint=fp_v1,
        )
        self.assertFalse(stale.accepted)
        self.assertEqual(stale.reject_reason, REJECT_STALE_VERSION)
        self.assertEqual(stale.resulting_fingerprint, first.resulting_fingerprint)
        self.assertEqual(self.service.active_fingerprint(), first.resulting_fingerprint)
        self.assertNotIn("S-3", [r.rule_id for r in self.service.list_rules()])

        # Both the applied and the rejected commands are preserved in the audit log.
        log = self.service.list_change_log()
        logged_types = {(c.rule_id, c.applied) for c in log}
        self.assertIn(("S-2", True), logged_types)
        self.assertIn(("S-3", False), logged_types)
        rejected = [c for c in log if c.rule_id == "S-3"][0]
        self.assertEqual(rejected.reject_reason, REJECT_STALE_VERSION)
        self.assertEqual(rejected.expected_fingerprint, fp_v1)

    def test_withdraw_rule_guarded_and_change_log_retained(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        fp_v1 = self.service.active_fingerprint()

        stale = self.service.withdraw_rule("S-1", expected_fingerprint="bogus-old-fp")
        self.assertFalse(stale.accepted)
        self.assertEqual(stale.reject_reason, REJECT_STALE_VERSION)
        self.assertEqual(self.service.active_fingerprint(), fp_v1)

        missing = self.service.withdraw_rule("S-NOPE", expected_fingerprint=fp_v1)
        self.assertFalse(missing.accepted)
        self.assertEqual(missing.reject_reason, REJECT_RULE_NOT_FOUND)

        done = self.service.withdraw_rule("S-1", expected_fingerprint=fp_v1)
        self.assertTrue(done.accepted)
        decision = self.service.evaluate_route("KMG", "SHA", "2026-12-04T08:00:00Z")
        self.assertTrue(decision.deliverable)
        self.assertEqual(decision.action, "OPEN")

        # Withdrawn rule leaves arbitration but is never deleted from the record.
        self.assertEqual(self.service.list_rules(), [])
        withdrawn = self.service.list_rules(include_withdrawn=True)
        self.assertEqual([r.rule_id for r in withdrawn], ["S-1"])
        self.assertEqual(withdrawn[0].status, RULE_STATUS_WITHDRAWN)
        log = self.service.list_change_log(rule_id="S-1")
        self.assertEqual(len(log), 3)
        # Initial upsert applied, stale withdraw rejected, guarded withdraw applied.
        self.assertEqual([c.applied for c in log], [True, False, True])

    def test_change_log_survives_database_reopen(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        self.service.withdraw_rule("S-1", expected_fingerprint=self.service.active_fingerprint())
        reopened = FlightRouteGateService(ColdChainDatabase(self.db_path))
        log = reopened.list_change_log()
        self.assertGreaterEqual(len(log), 2)
        self.assertEqual(log[-1].command_type, "WITHDRAW_RULE")
        self.assertTrue(log[-1].applied)

    def test_snapshot_evaluation_uses_single_consistent_route_state(self) -> None:
        self.service.upsert_rule(_suspend_rule("S-1"))
        self.service.upsert_rule(
            FlightSuspensionRule(
                rule_id="D-1",
                origin_hub="DLU",
                dest_hub="SHA",
                action=ACTION_DELAY_CAP,
                priority=60,
                effective_from="2026-12-04T00:00:00Z",
                effective_to="2026-12-04T18:00:00Z",
                reason_code="CAP",
                reason_detail="限箱",
                max_cartons_override=4,
            )
        )
        snapshot = self.service.evaluate_routes_snapshot(
            [("KMG", "SHA"), ("DLU", "SHA"), ("CAN", "SHA")],
            "2026-12-04T08:00:00Z",
        )
        self.assertEqual(snapshot.route_fingerprint, self.service.active_fingerprint())
        self.assertEqual(len(snapshot.decisions), 3)
        fps = {d.route_fingerprint for d in snapshot.decisions}
        self.assertEqual(fps, {snapshot.route_fingerprint})
        decisions = snapshot.decision_map()
        self.assertEqual(decisions[("KMG", "SHA")].action, ACTION_SUSPEND)
        self.assertEqual(decisions[("DLU", "SHA")].action, ACTION_DELAY_CAP)
        self.assertEqual(decisions[("CAN", "SHA")].action, "OPEN")


if __name__ == "__main__":
    unittest.main()
