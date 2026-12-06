"""Unit tests for M7 floral_drop_ledger conservation auditing, SQLite WAL, and atomic JSON export."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from flower_cold_recall.bouquet_recall_ranker import (
    DROP_CAT_FLIGHT_SUSPENDED,
    DROP_CAT_PACKING_QUOTA,
    DROP_CAT_VASE_EMBARGO,
    DeliverableBouquetOffer,
    DroppedLotRecord,
    RankedBouquetResult,
)
from flower_cold_recall.core import ColdChainDatabase
from flower_cold_recall.floral_drop_ledger import (
    OUTBOUND_SHIPPED,
    RECALL_ACTION_UNSHIPPED,
    RECALL_ACTION_VOUCHER_RETAINED,
    RELEASE_RECALLED,
    RELEASE_RELEASED,
    ConservationAuditError,
    FloralDropLedgerService,
)


def _make_ranked_result(run_id: str = "RUN-001", recalled_override: int | None = None) -> RankedBouquetResult:
    offers = (
        DeliverableBouquetOffer(
            lot_id="LOT-OK-1",
            cultivar_code="ROSE-A",
            cultivar_name="卡布奇诺玫瑰",
            origin_hub="YXI",
            dest_hub="SHA",
            final_rank=1,
            pre_gate_rank=2,
            blended_fusion_score=0.78,
            ips_propensity=0.25,
            ips_boost_factor=1.18,
            route_action="OPEN",
            delay_factor=1.0,
            final_score=0.92,
            deliverable_posterior=1.0,
            required_cartons=2,
            required_weight_kg=28.0,
        ),
    )
    dropped = (
        DroppedLotRecord(
            lot_id="LOT-D1",
            cultivar_code="ROSE-B",
            origin_hub="KMG",
            dest_hub="SHA",
            drop_category=DROP_CAT_VASE_EMBARGO,
            reason_code="BOTRYTIS",
            reason_detail="花期跌破48h",
            pre_gate_fused_score=0.81,
            upstream_ref_id="EMB-V1",
        ),
        DroppedLotRecord(
            lot_id="LOT-D2",
            cultivar_code="ROSE-C",
            origin_hub="KMG",
            dest_hub="SHA",
            drop_category=DROP_CAT_FLIGHT_SUSPENDED,
            reason_code="FOG_STOP",
            reason_detail="昆明停航",
            pre_gate_fused_score=0.75,
            upstream_ref_id="FLT-01",
        ),
        DroppedLotRecord(
            lot_id="LOT-D3",
            cultivar_code="ROSE-D",
            origin_hub="CAN",
            dest_hub="SHA",
            drop_category=DROP_CAT_PACKING_QUOTA,
            reason_code="QUOTA_CARTON_OVERFLOW",
            reason_detail="超箱数配额",
            pre_gate_fused_score=0.62,
            upstream_ref_id="CAN->SHA",
        ),
    )
    recalled = recalled_override if recalled_override is not None else (len(offers) + len(dropped))
    return RankedBouquetResult(
        run_id=run_id,
        query_id="Q-LED-01",
        florist_id="FL-01",
        dest_hub="SHA",
        as_of_ts="2026-12-04T08:30:00Z",
        recalled_count=recalled,
        deliverable_offers=offers,
        dropped_lots=dropped,
        metrics={"status_code": "OK"},
        cache_key="cache-key-001",
        cache_status="MISS_COLD",
        invalidated_reason=None,
        embargo_fingerprint="emb-001",
        route_fingerprint="rte-001",
        policy_fingerprint="pol-001",
    )


class TestFloralDropLedger(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fcr_m7_")
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.db = ColdChainDatabase(self.db_path)
        self.service = FloralDropLedgerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_and_exact_conservation_counts(self) -> None:
        res = _make_ranked_result("RUN-001")
        rec = self.service.record(res)
        self.assertTrue(rec.conservation_verified)
        self.assertEqual(rec.recalled_count, 4)
        self.assertEqual(rec.deliverable_count, 1)
        self.assertEqual(rec.dropped_vase_embargo, 1)
        self.assertEqual(rec.dropped_flight_suspended, 1)
        self.assertEqual(rec.dropped_packing_quota, 1)
        self.assertEqual(rec.dropped_total, 3)

    def test_conservation_violation_raises_audit_error(self) -> None:
        bad = _make_ranked_result("RUN-BAD", recalled_override=9)
        with self.assertRaises(ConservationAuditError):
            self.service.record(bad)

    def test_idempotent_upsert_for_same_run_id(self) -> None:
        res = _make_ranked_result("RUN-IDEM")
        self.service.record(res)
        self.service.record(res)
        self.assertEqual(len(self.service.list_runs()), 1)
        self.assertEqual(len(self.service.list_drop_details("RUN-IDEM")), 3)

    def test_summary_aggregates_multiple_runs_by_category_and_hub(self) -> None:
        self.service.record(_make_ranked_result("RUN-A"))
        self.service.record(_make_ranked_result("RUN-B"))
        summary = self.service.summary()
        self.assertEqual(summary.total_runs, 2)
        self.assertEqual(summary.total_recalled, 8)
        self.assertEqual(summary.total_deliverable, 2)
        self.assertEqual(summary.total_dropped, 6)
        self.assertTrue(summary.all_runs_conserved)
        self.assertEqual(summary.dropped_by_origin_hub["KMG"], 4)
        self.assertEqual(summary.dropped_by_origin_hub["CAN"], 2)

    def test_atomic_json_export_roundtrip_and_digest(self) -> None:
        self.service.record(_make_ranked_result("RUN-EXP"))
        out_path = Path(self._tmp.name) / "exports" / "drop_ledger.json"
        receipt = self.service.export_json(out_path)
        self.assertTrue(out_path.is_file())
        self.assertTrue(receipt.conservation_exact)
        self.assertEqual(receipt.run_count, 1)
        self.assertEqual(receipt.drop_detail_count, 3)

        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["ledger_summary"]["total_dropped"], 3)
        self.assertEqual(len(loaded["drop_details"]), 3)

    def test_wal_persistence_across_database_reopen(self) -> None:
        self.service.record(_make_ranked_result("RUN-WAL"))
        reopened = FloralDropLedgerService(ColdChainDatabase(self.db_path))
        summary = reopened.summary()
        self.assertEqual(summary.total_runs, 1)
        self.assertEqual(summary.runs[0].run_id, "RUN-WAL")


class TestLateSuspensionRecall(unittest.TestCase):
    """Guards for late-arriving suspension recall over released (unshipped) runs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fcr_m7_recall_")
        self.db_path = Path(self._tmp.name) / "ledger_recall.sqlite3"
        self.db = ColdChainDatabase(self.db_path)
        self.service = FloralDropLedgerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _record(self, run_id: str, *, origin: str = "YXI", as_of: str = "2026-12-04T08:30:00Z") -> None:
        base = _make_ranked_result(run_id)
        offers = tuple(replace(o, origin_hub=origin) for o in base.deliverable_offers)
        self.service.record(replace(base, deliverable_offers=offers, as_of_ts=as_of))

    def _recall(self, **overrides) -> object:
        params = {
            "origin_hub": "YXI",
            "dest_hub": "SHA",
            "effective_from": "2026-12-04T06:00:00Z",
            "effective_to": "2026-12-04T12:00:00Z",
            "rule_id": "FLT-LATE-01",
            "reason_detail": "晚到停航补录",
        }
        params.update(overrides)
        return self.service.recall_late_suspension(**params)

    def test_unshipped_release_recalled_shipped_voucher_retained(self) -> None:
        self._record("RUN-SHIP")
        self._record("RUN-PEND")
        self.service.mark_outbound("RUN-SHIP")

        report = self._recall()
        self.assertEqual(report.recalled_run_ids, ("RUN-PEND",))
        self.assertEqual(report.voucher_retained_run_ids, ("RUN-SHIP",))

        shipped = self.service.list_runs(run_id="RUN-SHIP")[0]
        self.assertEqual(shipped.outbound_status, OUTBOUND_SHIPPED)
        self.assertEqual(shipped.release_status, RELEASE_RELEASED)

        pending = self.service.list_runs(run_id="RUN-PEND")[0]
        self.assertEqual(pending.release_status, RELEASE_RECALLED)

        recalls = self.service.list_recalls()
        self.assertEqual(len(recalls), 2)
        by_run = {r.run_id: r for r in recalls}
        self.assertEqual(by_run["RUN-SHIP"].action, RECALL_ACTION_VOUCHER_RETAINED)
        self.assertEqual(by_run["RUN-PEND"].action, RECALL_ACTION_UNSHIPPED)

        # A second sweep does not double-recall an already recalled run.
        second = self._recall()
        self.assertEqual(second.recalled_run_ids, ())
        self.assertEqual(second.voucher_retained_run_ids, ("RUN-SHIP",))

    def test_recall_scope_respects_window_dest_and_origin(self) -> None:
        self._record("RUN-IN", origin="YXI", as_of="2026-12-04T08:30:00Z")
        self._record("RUN-EARLY", origin="YXI", as_of="2026-12-04T05:00:00Z")
        self._record("RUN-EDGE", origin="YXI", as_of="2026-12-04T12:00:00Z")
        self._record("RUN-ORIGIN", origin="CAN", as_of="2026-12-04T08:30:00Z")

        report = self._recall()
        self.assertEqual(report.recalled_run_ids, ("RUN-IN",))
        untouched = {
            r.run_id: r.release_status
            for r in self.service.list_runs()
            if r.run_id != "RUN-IN"
        }
        self.assertEqual(
            untouched,
            {"RUN-EARLY": RELEASE_RELEASED, "RUN-EDGE": RELEASE_RELEASED, "RUN-ORIGIN": RELEASE_RELEASED},
        )

    def test_recall_records_persist_and_summary_and_export_stay_conserved(self) -> None:
        self._record("RUN-A")
        self._record("RUN-B")
        self.service.mark_outbound("RUN-A")
        self._recall()

        summary = self.service.summary()
        self.assertTrue(summary.all_runs_conserved)
        self.assertEqual(
            summary.total_recalled,
            summary.total_deliverable + summary.total_dropped,
        )
        self.assertEqual(summary.recalled_unshipped_count, 1)
        self.assertEqual(summary.voucher_retained_count, 1)

        reopened = FloralDropLedgerService(ColdChainDatabase(self.db_path))
        self.assertEqual(len(reopened.list_recalls()), 2)
        self.assertEqual(
            reopened.list_runs(run_id="RUN-B")[0].release_status,
            RELEASE_RECALLED,
        )

        out_path = Path(self._tmp.name) / "export_with_recalls.json"
        receipt = reopened.export_json(out_path)
        self.assertTrue(receipt.conservation_exact)
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["release_recalls"]), 2)
        self.assertEqual(payload["ledger_summary"]["recalled_unshipped_count"], 1)

    def test_mark_outbound_unknown_run_and_invalid_window_rejected(self) -> None:
        with self.assertRaises(KeyError):
            self.service.mark_outbound("RUN-MISSING")
        with self.assertRaises(ValueError):
            self._recall(
                effective_from="2026-12-04T12:00:00Z",
                effective_to="2026-12-04T06:00:00Z",
            )


if __name__ == "__main__":
    unittest.main()
