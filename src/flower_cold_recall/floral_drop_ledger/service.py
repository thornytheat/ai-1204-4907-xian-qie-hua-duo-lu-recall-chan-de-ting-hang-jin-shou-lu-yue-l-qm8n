"""Public service facade for M7 floral_drop_ledger."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..bouquet_recall_ranker.contracts import RankedBouquetResult
from ..core.coldchain_db import ColdChainDatabase
from .conservation_store import FloralDropLedgerStore, verify_result_conservation
from .contracts import (
    LateSuspensionRecallReport,
    LedgerExportReceipt,
    LedgerRunRecord,
    LedgerSummaryReport,
    ReleaseRecallRecord,
)


class FloralDropLedgerService:
    """Persists recall drop attributions, verifies conservation, and exports atomic JSON receipts."""

    def __init__(self, db: ColdChainDatabase) -> None:
        self._store = FloralDropLedgerStore(db)

    def record(self, result: RankedBouquetResult) -> LedgerRunRecord:
        return self._store.record_ranked_run(result)

    def mark_outbound(self, run_id: str) -> LedgerRunRecord:
        return self._store.mark_outbound(run_id)

    def recall_late_suspension(
        self,
        *,
        origin_hub: str,
        dest_hub: str,
        effective_from: str,
        effective_to: str,
        rule_id: str,
        reason_detail: str = "",
    ) -> LateSuspensionRecallReport:
        return self._store.recall_late_suspension(
            origin_hub=origin_hub,
            dest_hub=dest_hub,
            effective_from=effective_from,
            effective_to=effective_to,
            rule_id=rule_id,
            reason_detail=reason_detail,
        )

    def list_recalls(self, run_id: str | None = None) -> list[ReleaseRecallRecord]:
        return self._store.load_recalls(run_id=run_id)

    def summary(self, run_id: str | None = None) -> LedgerSummaryReport:
        return self._store.build_summary(run_id=run_id)

    def list_runs(self, run_id: str | None = None) -> list[LedgerRunRecord]:
        return self._store.load_runs(run_id=run_id)

    def list_drop_details(self, run_id: str | None = None) -> list[dict[str, Any]]:
        return self._store.load_drop_details(run_id=run_id)

    def export_json(
        self,
        target_path: str | Path,
        run_id: str | None = None,
    ) -> LedgerExportReceipt:
        return self._store.export_atomic_json(target_path=target_path, run_id=run_id)

    @staticmethod
    def verify_conservation(result: RankedBouquetResult) -> dict[str, int | bool]:
        vase_cnt, flight_cnt, quota_cnt = verify_result_conservation(result)
        return {
            "conservation_exact": True,
            "recalled_count": result.recalled_count,
            "deliverable_count": result.deliverable_count,
            "dropped_vase_embargo": vase_cnt,
            "dropped_flight_suspended": flight_cnt,
            "dropped_packing_quota": quota_cnt,
        }
