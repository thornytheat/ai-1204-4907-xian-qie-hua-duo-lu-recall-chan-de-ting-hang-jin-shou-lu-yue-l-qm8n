"""Structured JSON CLI for flower_cold_recall: demo, degraded, embargo, recall, ledger, and routecmd."""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .api import FloralRecallRuntime
from .core import default_sample_dir
from .flight_route_gate import (
    ACTION_RESUME,
    ACTION_SUSPEND,
    FlightSuspensionRule,
    RouteCommand,
    COMMAND_UPSERT_RULE,
)
from .floral_query_matcher import (
    FloralLotProfile,
    FloristOrderHistory,
    FloristSearchQuery,
)
from .vase_life_embargo import EmbargoBatchVersion


def _resolve_db_path(db_arg: str | None, temp_dir: Path) -> Path:
    if db_arg:
        return Path(db_arg)
    return temp_dir / "flower_cold_recall.sqlite3"


def run_demo_scenario(db_path: Path, sample_dir: Path, export_path: Path) -> dict[str, Any]:
    """Run all normal florist sourcing queries end-to-end and export conservation ledger."""
    runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir, bootstrap_samples=True)
    query_results = [
        runtime.execute_end_to_end_query(query, record_ledger=True)
        for query in runtime.sample_queries
    ]
    # Re-run first query to verify cache HIT when upstream fingerprints are unchanged.
    cache_hit_check = runtime.execute_end_to_end_query(
        runtime.sample_queries[0],
        record_ledger=False,
    )
    export_receipt = runtime.ledger.export_json(export_path)
    summary = runtime.ledger.summary()
    return {
        "mode": "demo",
        "db_journal_mode": runtime.db.journal_mode,
        "embargo_fingerprint": runtime.embargo.active_fingerprint(),
        "route_fingerprint": runtime.route_gate.active_fingerprint(),
        "queries_executed": len(query_results),
        "cache_hit_verification": {
            "query_id": runtime.sample_queries[0].query_id,
            "cache_status": cache_hit_check["ranking"]["cache_status"],
            "cache_key": cache_hit_check["ranking"]["cache_key"],
        },
        "results": query_results,
        "ledger_summary": summary.to_dict(),
        "export_receipt": export_receipt.to_dict(),
    }


def run_degraded_scenarios(db_path: Path, sample_dir: Path) -> dict[str, Any]:
    """Exercise all adversarial and degraded edge cases cleanly without exceptions."""
    runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir, bootstrap_samples=True)
    with (sample_dir / "degraded_recall_scenarios.json").open("r", encoding="utf-8") as fh:
        degraded = json.load(fh)
    with (sample_dir / "vase_life_embargo_batches.json").open("r", encoding="utf-8") as fh:
        embargo_samples = json.load(fh)

    base_query = runtime.sample_queries[0]
    base_bundle = runtime.matcher.recall(base_query, runtime.catalog_lots, runtime.order_history)

    # 1. 1000x constant scaling on one channel leaves calibrated rank order invariant.
    scale_cfg = degraded["channel_scale_attack"]
    scale_report = runtime.fusion.verify_scale_invariance(
        base_bundle,
        target_channel=str(scale_cfg["scale_channel"]),
        scale_factor=float(scale_cfg["scale_factor"]),
    )

    # 2. Extreme +/-400 logits LogSumExp & Softmax stability.
    logit_cfg = degraded["extreme_logits_case"]
    pos_stability = runtime.fusion.check_logit_stability(
        logit_cfg["logits_positive"],
        temperature=float(logit_cfg.get("temperature", 1.0)),
    )
    neg_stability = runtime.fusion.check_logit_stability(
        logit_cfg["logits_negative"],
        temperature=float(logit_cfg.get("temperature", 1.0)),
    )

    # 3. Inject future harvest lot & future repurchase order; verify historical scores unchanged.
    leak_cfg = degraded["future_harvest_leak"]
    aug_lots = list(runtime.catalog_lots) + [FloralLotProfile.from_dict(leak_cfg["future_lot"])]
    aug_orders = list(runtime.order_history) + [
        FloristOrderHistory.from_dict(leak_cfg["future_order"])
    ]
    aug_bundle = runtime.matcher.recall(base_query, aug_lots, aug_orders)
    bm25_before = [(h.lot_id, round(h.raw_score, 10)) for h in base_bundle.channel_hits["variety_bm25"]]
    bm25_after = [(h.lot_id, round(h.raw_score, 10)) for h in aug_bundle.channel_hits["variety_bm25"]]
    rep_before = [
        (h.lot_id, round(h.raw_score, 10)) for h in base_bundle.channel_hits["florist_repurchase"]
    ]
    rep_after = [
        (h.lot_id, round(h.raw_score, 10)) for h in aug_bundle.channel_hits["florist_repurchase"]
    ]

    # 4. Publish overlapping embargo window and verify rejection + conflict audit.
    conflict_pub = runtime.embargo.publish_from_dict(embargo_samples["overlapping_conflict_draft"])

    # 5. Zero-deliverable query safe metric degradation without ZeroDivisionError.
    zero_query = FloristSearchQuery.from_dict(degraded["zero_deliverable_query"])
    zero_outcome = runtime.execute_end_to_end_query(zero_query, record_ledger=True)

    # 6. Publish a fresh valid embargo and confirm stale recall cache invalidates automatically.
    first_rank = runtime.ranker.rank_deliverable_bouquets(base_query, base_bundle)
    new_embargo = runtime.embargo.publish(
        EmbargoBatchVersion(
            version_id="EMB-20261204-V99",
            lot_id="LOT-YXI-261204-09",
            cultivar_code="ROSE-CAPPUC-A",
            origin_hub="YXI",
            effective_from="2026-12-04T06:00:00Z",
            effective_to="2026-12-04T18:00:00Z",
            measured_vase_hours=36.0,
            decay_grade="STEM_BEND",
            embargo_reason="采后冷链断温触发卡布奇诺09批次临时禁售",
            published_by="qc-yuxi-live",
        )
    )
    second_rank = runtime.ranker.rank_deliverable_bouquets(base_query, base_bundle)

    return {
        "mode": "degraded",
        "channel_scale_invariance": scale_report,
        "extreme_logits_stability": {
            "positive_extreme": pos_stability.to_dict(),
            "negative_extreme": neg_stability.to_dict(),
        },
        "future_leakage_isolation": {
            "excluded_future_lot_ids": list(aug_bundle.excluded_future_lot_ids),
            "excluded_future_order_count": aug_bundle.excluded_future_order_count,
            "bm25_scores_identical": bm25_before == bm25_after,
            "repurchase_scores_identical": rep_before == rep_after,
        },
        "overlapping_embargo_guard": conflict_pub.to_dict(),
        "zero_deliverable_degradation": {
            "query_id": zero_query.query_id,
            "deliverable_count": zero_outcome["ranking"]["deliverable_count"],
            "dropped_count": zero_outcome["ranking"]["dropped_count"],
            "conservation_exact": zero_outcome["ranking"]["conservation_exact"],
            "metrics": zero_outcome["ranking"]["metrics"],
        },
        "cache_invalidation_propagation": {
            "first_cache_status": first_rank.cache_status,
            "embargo_published": new_embargo.accepted,
            "second_cache_status": second_rank.cache_status,
            "invalidated_reason": second_rank.invalidated_reason,
            "lot_09_removed_from_deliverable": all(
                o.lot_id != "LOT-YXI-261204-09" for o in second_rank.deliverable_offers
            ),
        },
    }


def run_route_command_scenario(db_path: Path, sample_dir: Path) -> dict[str, Any]:
    """Demonstrate resume takeover, stale-version rejection, and late-suspension recall."""
    runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir, bootstrap_samples=True)
    probe_ts = "2026-12-04T08:30:00Z"

    # 1. Baseline: KMG->SHA morning window is suspended by the loaded schedule.
    before = runtime.route_gate.evaluate_route("KMG", "SHA", probe_ts)

    # 2. Resume command arrives: it releases the route immediately by taking over
    #    the earlier-issued suspension window (command_seq ordering + priority check).
    resume_rule = FlightSuspensionRule(
        rule_id="FLT-KMG-SHA-RESUME-01",
        origin_hub="KMG",
        dest_hub="SHA",
        action=ACTION_RESUME,
        priority=100,
        effective_from="2026-12-04T06:00:00Z",
        effective_to="2026-12-04T12:00:00Z",
        reason_code="FOG_LIFTED_RESUME",
        reason_detail="大雾解除复航令，即令即放开查花",
    )
    resume_result = runtime.route_gate.upsert_rule_guarded(
        resume_rule,
        expected_fingerprint=runtime.route_gate.active_fingerprint(),
    )
    after_resume = runtime.route_gate.evaluate_route("KMG", "SHA", probe_ts)

    # 3. Two sourcing runs release KMG lots while the route is open.
    query_a = runtime.sample_queries[0]
    query_b = replace(query_a, query_id=f"{query_a.query_id}-B")
    run_a = runtime.execute_end_to_end_query(query_a, record_ledger=True)
    run_b = runtime.execute_end_to_end_query(query_b, record_ledger=True)
    run_a_id = run_a["ledger_record"]["run_id"]
    run_b_id = run_b["ledger_record"]["run_id"]
    snapshot_consistent = all(
        rec["route_fingerprint"] == runtime.route_gate.active_fingerprint()
        for rec in (run_a["ledger_record"], run_b["ledger_record"])
    )

    # 4. Run A leaves the warehouse (出库); run B is still pending.
    runtime.ledger.mark_outbound(run_a_id)

    # 5. A late-arriving suspension covers the same window: unshipped run B is
    #    recalled, shipped run A keeps its original voucher.
    late_suspend = FlightSuspensionRule(
        rule_id="FLT-KMG-SHA-FOG-01-LATE",
        origin_hub="KMG",
        dest_hub="SHA",
        action=ACTION_SUSPEND,
        priority=100,
        effective_from="2026-12-04T06:00:00Z",
        effective_to="2026-12-04T12:00:00Z",
        reason_code="COLDCHAIN_AIR_SUSPENDED",
        reason_detail="补发的二次停航令（晚到但生效更早）",
        max_cartons_override=0,
    )
    late_outcome = runtime.apply_route_commands(
        [
            RouteCommand(
                command_type=COMMAND_UPSERT_RULE,
                rule=late_suspend,
                rule_id=late_suspend.rule_id,
                expected_fingerprint=runtime.route_gate.active_fingerprint(),
            )
        ]
    )
    after_late_suspend = runtime.route_gate.evaluate_route("KMG", "SHA", probe_ts)

    # 6. A concurrent command carrying a stale version is rejected and logged.
    stale_outcome = runtime.apply_route_commands(
        [
            RouteCommand(
                command_type=COMMAND_UPSERT_RULE,
                rule=FlightSuspensionRule(
                    rule_id="FLT-KMG-SHA-STALE-99",
                    origin_hub="KMG",
                    dest_hub="SHA",
                    action=ACTION_RESUME,
                    priority=120,
                    effective_from="2026-12-04T06:00:00Z",
                    effective_to="2026-12-04T12:00:00Z",
                    reason_code="STALE_REPLAY",
                    reason_detail="并发改令携带旧版本指纹",
                ),
                rule_id="FLT-KMG-SHA-STALE-99",
                expected_fingerprint=resume_result.previous_fingerprint,
            )
        ]
    )

    ledger_summary = runtime.ledger.summary()
    run_a_after = runtime.ledger.list_runs(run_id=run_a_id)[0]
    run_b_after = runtime.ledger.list_runs(run_id=run_b_id)[0]
    return {
        "mode": "routecmd",
        "probe_ts": probe_ts,
        "baseline_decision": before.to_dict(),
        "resume_command": resume_result.to_dict(),
        "after_resume_decision": after_resume.to_dict(),
        "released_runs": [run_a_id, run_b_id],
        "snapshot_fingerprint_consistent": snapshot_consistent,
        "late_suspend_outcome": late_outcome,
        "after_late_suspend_decision": after_late_suspend.to_dict(),
        "stale_command_outcome": stale_outcome,
        "run_states_after_recall": {
            run_a_id: {
                "outbound_status": run_a_after.outbound_status,
                "release_status": run_a_after.release_status,
            },
            run_b_id: {
                "outbound_status": run_b_after.outbound_status,
                "release_status": run_b_after.release_status,
            },
        },
        "change_log": [c.to_dict() for c in runtime.route_gate.list_change_log()],
        "ledger_summary": ledger_summary.to_dict(),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flower_cold_recall",
        description="Fresh-cut flower multi-channel recall and cold-chain fulfillment CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run normal florist sourcing pipeline end-to-end")
    p_demo.add_argument("--db", default=None, help="Optional SQLite WAL database path")
    p_demo.add_argument("--sample-dir", default=None, help="Sample data directory")
    p_demo.add_argument("--export", default=None, help="Optional atomic JSON ledger export path")

    p_deg = sub.add_parser("degraded", help="Run degraded & adversarial trap verification suite")
    p_deg.add_argument("--db", default=None, help="Optional SQLite WAL database path")
    p_deg.add_argument("--sample-dir", default=None, help="Sample data directory")

    p_emb = sub.add_parser("embargo", help="Inspect or publish vase-life decay embargo versions")
    p_emb.add_argument("--db", default=None, help="SQLite WAL database path")
    p_emb.add_argument("--publish", default=None, help="Path to JSON embargo version file")
    p_emb.add_argument("--all", action="store_true", help="Include revoked versions")

    p_rec = sub.add_parser("recall", help="Execute multi-channel recall and fulfillment ranking")
    p_rec.add_argument("--db", default=None, help="SQLite WAL database path")
    p_rec.add_argument("--query-id", default="CLI-Q-001", help="Query identifier")
    p_rec.add_argument("--florist-id", default="FL-SH-001", help="Florist account ID")
    p_rec.add_argument("--query", default="红玫瑰 婚礼 长花期", help="Sourcing query text")
    p_rec.add_argument("--dest-hub", default="SHA", help="Destination airport hub code")
    p_rec.add_argument("--stems", type=int, default=400, help="Requested stem quantity")
    p_rec.add_argument("--as-of", default="2026-12-04T08:30:00Z", help="UTC evaluation timestamp")

    p_led = sub.add_parser("ledger", help="Inspect or export drop conservation ledger")
    p_led.add_argument("--db", default=None, help="SQLite WAL database path")
    p_led.add_argument("--run-id", default=None, help="Optional run ID filter")
    p_led.add_argument("--export", default=None, help="Optional atomic JSON export file path")

    p_cmd = sub.add_parser(
        "routecmd",
        help="Demo resume takeover, stale-version rejection and late-suspension recall",
    )
    p_cmd.add_argument("--db", default=None, help="SQLite WAL database path")
    p_cmd.add_argument("--sample-dir", default=None, help="Sample data directory")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="fcr_cli_") as tmp_str:
        tmp_dir = Path(tmp_str)
        sample_dir = Path(getattr(args, "sample_dir", None) or default_sample_dir())
        db_path = _resolve_db_path(getattr(args, "db", None), tmp_dir)

        if args.command == "demo":
            export_path = (
                Path(args.export) if args.export else (tmp_dir / "demo_drop_ledger.json")
            )
            output = run_demo_scenario(db_path, sample_dir, export_path)
        elif args.command == "degraded":
            output = run_degraded_scenarios(db_path, sample_dir)
        elif args.command == "embargo":
            runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir)
            if args.publish:
                with Path(args.publish).open("r", encoding="utf-8") as fh:
                    emb_payload = json.load(fh)
                pub = runtime.embargo.publish_from_dict(emb_payload)
                output = {"mode": "embargo_publish", "result": pub.to_dict()}
            else:
                versions = runtime.embargo.list_versions(active_only=not args.all)
                conflicts = runtime.embargo.list_conflicts()
                output = {
                    "mode": "embargo_list",
                    "embargo_fingerprint": runtime.embargo.active_fingerprint(),
                    "versions": [v.to_dict() for v in versions],
                    "conflicts": [c.to_dict() for c in conflicts],
                }
        elif args.command == "recall":
            runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir)
            query = FloristSearchQuery(
                query_id=args.query_id,
                florist_id=args.florist_id,
                query_text=args.query,
                preferred_colors=("深红", "亮红"),
                dest_hub=args.dest_hub.upper(),
                requested_stems=args.stems,
                min_vase_hours=60.0,
                query_ts=args.as_of,
                query_vec=(0.88, 0.25, 0.18, 0.82, 0.32, 0.58),
            )
            output = {
                "mode": "recall",
                **runtime.execute_end_to_end_query(query, record_ledger=True),
            }
        elif args.command == "ledger":
            runtime = FloralRecallRuntime(db_path=db_path, sample_dir=sample_dir)
            if not runtime.ledger.list_runs():
                runtime.execute_end_to_end_query(runtime.sample_queries[0], record_ledger=True)
            summary = runtime.ledger.summary(run_id=args.run_id)
            output: dict[str, Any] = {
                "mode": "ledger",
                "summary": summary.to_dict(),
            }
            if args.export:
                receipt = runtime.ledger.export_json(args.export, run_id=args.run_id)
                output["export_receipt"] = receipt.to_dict()
        elif args.command == "routecmd":
            output = run_route_command_scenario(db_path, sample_dir)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

        sys.stdout.write(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
