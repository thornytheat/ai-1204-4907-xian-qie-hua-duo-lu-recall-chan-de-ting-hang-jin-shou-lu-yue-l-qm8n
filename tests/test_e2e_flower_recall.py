"""End-to-end tests covering cross-module propagation, CLI commands, and HTTP dispatch."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from flower_cold_recall.api import FloralRecallRuntime, dispatch
from flower_cold_recall.cli import main as cli_main


class TestEndToEndFlowerRecall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fcr_e2e_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.runtime = FloralRecallRuntime(db_path=self.db_path, bootstrap_samples=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_http_healthz_and_routes_catalog(self) -> None:
        status_h, body_h = dispatch("GET", "/healthz", runtime=self.runtime)
        self.assertEqual(status_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["db_journal_mode"], "wal")
        self.assertGreaterEqual(body_h["catalog_lots"], 10)

        status_r, body_r = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(status_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/bouquet/rank", paths)
        self.assertIn("/api/embargo/publish", paths)
        self.assertIn("/api/ledger/export", paths)

    def test_cross_module_embargo_publish_propagates_to_route_ranker_and_ledger(self) -> None:
        q = self.runtime.sample_queries[0].to_dict()
        status1, body1 = dispatch("POST", "/api/bouquet/rank", {"query": q}, runtime=self.runtime)
        self.assertEqual(status1, 200)
        self.assertTrue(body1["ranking"]["conservation_exact"])
        old_route_fp = self.runtime.route_gate.active_fingerprint()

        # Second identical request hits cache
        _, body2 = dispatch(
            "POST",
            "/api/bouquet/rank",
            {"query": q, "record_ledger": False},
            runtime=self.runtime,
        )
        self.assertEqual(body2["ranking"]["cache_status"], "HIT")

        # Publish new embargo on LOT-YXI-261204-09 via HTTP API
        pub_status, pub_body = dispatch(
            "POST",
            "/api/embargo/publish",
            {
                "version_id": "EMB-E2E-LIVE-01",
                "lot_id": "LOT-YXI-261204-09",
                "cultivar_code": "ROSE-CAPPUC-A",
                "origin_hub": "YXI",
                "effective_from": "2026-12-04T06:00:00Z",
                "effective_to": "2026-12-04T18:00:00Z",
                "measured_vase_hours": 33.0,
                "decay_grade": "COLD_BREAK",
                "embargo_reason": "玉溪冷链车温控异常",
            },
            runtime=self.runtime,
        )
        self.assertEqual(pub_status, 200)
        self.assertTrue(pub_body["accepted"])
        self.assertNotEqual(self.runtime.route_gate.active_fingerprint(), old_route_fp)

        # Next bouquet rank MUST invalidate cache and move LOT-YXI-261204-09 into dropped lots
        status3, body3 = dispatch("POST", "/api/bouquet/rank", {"query": q}, runtime=self.runtime)
        self.assertEqual(status3, 200)
        self.assertEqual(body3["ranking"]["cache_status"], "MISS_INVALIDATED")
        deliverable_ids = [o["lot_id"] for o in body3["ranking"]["deliverable_offers"]]
        self.assertNotIn("LOT-YXI-261204-09", deliverable_ids)

        # Ledger summary and atomic export verify exact conservation
        s_led, led_body = dispatch("GET", "/api/ledger/summary", runtime=self.runtime)
        self.assertEqual(s_led, 200)
        self.assertTrue(led_body["conservation_exact"])
        self.assertEqual(led_body["total_runs"], 2)

        export_file = str(Path(self._tmp.name) / "api_ledger.json")
        s_exp, exp_body = dispatch(
            "POST",
            "/api/ledger/export",
            {"export_path": export_file},
            runtime=self.runtime,
        )
        self.assertEqual(s_exp, 200)
        self.assertTrue(exp_body["conservation_exact"])
        self.assertTrue(Path(export_file).is_file())

    def test_route_commands_api_resume_takeover_and_late_recall(self) -> None:
        # Baseline: KMG->SHA is suspended at the sample query timestamp.
        q = self.runtime.sample_queries[0].to_dict()
        status0, before = dispatch(
            "POST",
            "/api/routes/evaluate",
            {"origin_hub": "KMG", "dest_hub": "SHA", "as_of_ts": "2026-12-04T08:30:00Z"},
            runtime=self.runtime,
        )
        self.assertEqual(status0, 200)
        self.assertEqual(before["action"], "SUSPEND")

        # Resume command releases the route immediately (takes over the suspend window).
        fp = self.runtime.route_gate.active_fingerprint()
        status1, resume_out = dispatch(
            "POST",
            "/api/routes/commands",
            {
                "commands": [
                    {
                        "command_type": "UPSERT_RULE",
                        "expected_fingerprint": fp,
                        "rule": {
                            "rule_id": "FLT-KMG-SHA-RESUME-E2E",
                            "origin_hub": "KMG",
                            "dest_hub": "SHA",
                            "action": "RESUME",
                            "priority": 100,
                            "effective_from": "2026-12-04T06:00:00Z",
                            "effective_to": "2026-12-04T12:00:00Z",
                            "reason_code": "FOG_LIFTED_RESUME",
                            "reason_detail": "复航即令放开",
                        },
                    }
                ]
            },
            runtime=self.runtime,
        )
        self.assertEqual(status1, 200)
        self.assertTrue(resume_out["all_accepted"])
        _, after_resume = dispatch(
            "POST",
            "/api/routes/evaluate",
            {"origin_hub": "KMG", "dest_hub": "SHA", "as_of_ts": "2026-12-04T08:30:00Z"},
            runtime=self.runtime,
        )
        self.assertEqual(after_resume["action"], "RESUME")
        self.assertTrue(after_resume["deliverable"])

        # Sourcing run releases offers; the ledger record shares the same route snapshot.
        status2, rank_body = dispatch("POST", "/api/bouquet/rank", {"query": q}, runtime=self.runtime)
        self.assertEqual(status2, 200)
        self.assertGreater(rank_body["ranking"]["deliverable_count"], 0)
        self.assertEqual(
            rank_body["ledger_record"]["route_fingerprint"],
            rank_body["ranking"]["route_fingerprint"],
        )
        run_id = rank_body["ledger_record"]["run_id"]
        released_origin = rank_body["ranking"]["deliverable_offers"][0]["origin_hub"]

        # Concurrent command carrying a stale version is rejected with 409 and logged.
        stale_status, stale_out = dispatch(
            "POST",
            "/api/routes/commands",
            {
                "commands": [
                    {
                        "command_type": "UPSERT_RULE",
                        "expected_fingerprint": fp,
                        "rule": {
                            "rule_id": "FLT-STALE-E2E",
                            "origin_hub": "KMG",
                            "dest_hub": "SHA",
                            "action": "RESUME",
                            "priority": 120,
                            "effective_from": "2026-12-04T06:00:00Z",
                            "effective_to": "2026-12-04T12:00:00Z",
                            "reason_code": "STALE_REPLAY",
                        },
                    }
                ]
            },
            runtime=self.runtime,
        )
        self.assertEqual(stale_status, 409)
        self.assertFalse(stale_out["all_accepted"])
        self.assertEqual(stale_out["results"][0]["reject_reason"], "STALE_VERSION_CONFLICT")

        # Ship the run, then a late suspension arrives covering the release window:
        # the shipped run keeps its voucher and only collects a retention record.
        status3, shipped = dispatch(
            "POST", "/api/ledger/outbound", {"run_id": run_id}, runtime=self.runtime
        )
        self.assertEqual(status3, 200)
        self.assertEqual(shipped["outbound_status"], "SHIPPED")

        status4, late_out = dispatch(
            "POST",
            "/api/routes/commands",
            {
                "commands": [
                    {
                        "command_type": "UPSERT_RULE",
                        "expected_fingerprint": self.runtime.route_gate.active_fingerprint(),
                        "rule": {
                            "rule_id": "FLT-LATE-E2E",
                            "origin_hub": released_origin,
                            "dest_hub": "SHA",
                            "action": "SUSPEND",
                            "priority": 100,
                            "effective_from": "2026-12-04T06:00:00Z",
                            "effective_to": "2026-12-04T12:00:00Z",
                            "reason_code": "LATE_SECOND_SUSPENSION",
                        },
                    }
                ]
            },
            runtime=self.runtime,
        )
        self.assertEqual(status4, 200)
        recalls = late_out["late_suspension_recalls"]
        self.assertEqual(len(recalls), 1)
        self.assertEqual(recalls[0]["voucher_retained_run_ids"], [run_id])
        self.assertEqual(recalls[0]["recalled_run_ids"], [])

        # Audit surfaces: change log keeps every command; recall records persist.
        _, changes = dispatch("GET", "/api/routes/changes", runtime=self.runtime)
        logged = {(c["rule_id"], c["applied"]) for c in changes["changes"]}
        self.assertIn(("FLT-KMG-SHA-RESUME-E2E", True), logged)
        self.assertIn(("FLT-STALE-E2E", False), logged)
        self.assertIn(("FLT-LATE-E2E", True), logged)

        _, recall_body = dispatch("GET", "/api/ledger/recalls", runtime=self.runtime)
        self.assertEqual(recall_body["recall_count"], 1)
        self.assertEqual(recall_body["recalls"][0]["action"], "VOUCHER_RETAINED")

        _, summary = dispatch("GET", "/api/ledger/summary", runtime=self.runtime)
        self.assertTrue(summary["conservation_exact"])
        self.assertEqual(summary["voucher_retained_count"], 1)

    def test_http_embargo_overlap_returns_409_conflict(self) -> None:
        status, body = dispatch(
            "POST",
            "/api/embargo/publish",
            {
                "version_id": "EMB-DUP-CONFLICT",
                "lot_id": "LOT-KMG-261204-01",
                "cultivar_code": "ROSE-CAROLA-A",
                "origin_hub": "KMG",
                "effective_from": "2026-12-04T10:00:00Z",
                "effective_to": "2026-12-04T18:00:00Z",
                "measured_vase_hours": 40.0,
                "decay_grade": "OVERLAP_TEST",
                "embargo_reason": "测试重叠冲突",
            },
            runtime=self.runtime,
        )
        self.assertEqual(status, 409)
        self.assertFalse(body["accepted"])
        self.assertEqual(body["status"], "OVERLAP_CONFLICT")

    def test_cli_demo_command_emits_valid_json_and_conserves(self) -> None:
        buf = io.StringIO()
        export_path = Path(self._tmp.name) / "cli_demo_ledger.json"
        with redirect_stdout(buf):
            code = cli_main(["demo", "--export", str(export_path)])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "demo")
        self.assertEqual(data["queries_executed"], 3)
        self.assertEqual(data["cache_hit_verification"]["cache_status"], "HIT")
        self.assertTrue(data["ledger_summary"]["conservation_exact"])
        self.assertTrue(export_path.is_file())

    def test_cli_degraded_command_verifies_all_adversarial_guards(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "degraded")
        self.assertTrue(data["channel_scale_invariance"]["order_identical"])
        self.assertTrue(data["extreme_logits_stability"]["positive_extreme"]["all_finite"])
        self.assertTrue(data["extreme_logits_stability"]["negative_extreme"]["all_finite"])
        self.assertTrue(data["future_leakage_isolation"]["bm25_scores_identical"])
        self.assertTrue(data["future_leakage_isolation"]["repurchase_scores_identical"])
        self.assertEqual(data["overlapping_embargo_guard"]["status"], "OVERLAP_CONFLICT")
        self.assertEqual(
            data["zero_deliverable_degradation"]["metrics"]["status_code"],
            "ZERO_DELIVERABLE",
        )
        self.assertEqual(
            data["cache_invalidation_propagation"]["second_cache_status"],
            "MISS_INVALIDATED",
        )

    def test_cli_recall_embargo_and_ledger_subcommands(self) -> None:
        db_arg = str(Path(self._tmp.name) / "cli_sub.sqlite3")
        for args in (
            ["embargo", "--db", db_arg],
            ["recall", "--db", db_arg, "--dest-hub", "SHA", "--stems", "400"],
            ["ledger", "--db", db_arg],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(args)
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIn("mode", parsed)


if __name__ == "__main__":
    unittest.main()
