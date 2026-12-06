"""Explicit data contracts for M7 cross-module recall drop attribution and conservation ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ConservationAuditError(ValueError):
    """Raised when recalled != deliverable + sum(dropped_by_category)."""


OUTBOUND_PENDING = "PENDING_OUTBOUND"
OUTBOUND_SHIPPED = "SHIPPED"

RELEASE_RELEASED = "RELEASED"
RELEASE_RECALLED = "RECALLED"

RECALL_ACTION_UNSHIPPED = "RECALLED_UNSHIPPED"
RECALL_ACTION_VOUCHER_RETAINED = "VOUCHER_RETAINED"


@dataclass(frozen=True)
class LedgerRunRecord:
    run_id: str
    query_id: str
    florist_id: str
    dest_hub: str
    as_of_ts: str
    recalled_count: int
    deliverable_count: int
    dropped_total: int
    dropped_vase_embargo: int
    dropped_flight_suspended: int
    dropped_packing_quota: int
    conservation_verified: bool
    cache_status: str
    embargo_fingerprint: str
    route_fingerprint: str
    policy_fingerprint: str
    metric_status: str
    outbound_status: str = OUTBOUND_PENDING
    release_status: str = RELEASE_RELEASED

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "query_id": self.query_id,
            "florist_id": self.florist_id,
            "dest_hub": self.dest_hub,
            "as_of_ts": self.as_of_ts,
            "recalled_count": self.recalled_count,
            "deliverable_count": self.deliverable_count,
            "dropped_total": self.dropped_total,
            "dropped_vase_embargo": self.dropped_vase_embargo,
            "dropped_flight_suspended": self.dropped_flight_suspended,
            "dropped_packing_quota": self.dropped_packing_quota,
            "conservation_verified": self.conservation_verified,
            "cache_status": self.cache_status,
            "embargo_fingerprint": self.embargo_fingerprint,
            "route_fingerprint": self.route_fingerprint,
            "policy_fingerprint": self.policy_fingerprint,
            "metric_status": self.metric_status,
            "outbound_status": self.outbound_status,
            "release_status": self.release_status,
        }


@dataclass(frozen=True)
class ReleaseRecallRecord:
    """Audit record for a late-suspension recall sweep over released runs."""

    recall_id: int
    run_id: str
    rule_id: str
    origin_hub: str
    dest_hub: str
    window_from: str
    window_to: str
    action: str
    outbound_status: str
    reason_detail: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "recall_id": self.recall_id,
            "run_id": self.run_id,
            "rule_id": self.rule_id,
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "window_from": self.window_from,
            "window_to": self.window_to,
            "action": self.action,
            "outbound_status": self.outbound_status,
            "reason_detail": self.reason_detail,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LateSuspensionRecallReport:
    """Outcome of recalling unshipped releases after a late-arriving suspension."""

    rule_id: str
    origin_hub: str
    dest_hub: str
    window_from: str
    window_to: str
    recalled_run_ids: tuple[str, ...] = field(default_factory=tuple)
    voucher_retained_run_ids: tuple[str, ...] = field(default_factory=tuple)
    records: tuple[ReleaseRecallRecord, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "window_from": self.window_from,
            "window_to": self.window_to,
            "recalled_run_ids": list(self.recalled_run_ids),
            "voucher_retained_run_ids": list(self.voucher_retained_run_ids),
            "recalled_unshipped_count": len(self.recalled_run_ids),
            "voucher_retained_count": len(self.voucher_retained_run_ids),
            "records": [r.to_dict() for r in self.records],
        }


@dataclass(frozen=True)
class LedgerSummaryReport:
    total_runs: int
    total_recalled: int
    total_deliverable: int
    total_dropped: int
    dropped_by_category: dict[str, int]
    dropped_by_origin_hub: dict[str, int]
    all_runs_conserved: bool
    runs: tuple[LedgerRunRecord, ...]
    recalled_unshipped_count: int = 0
    voucher_retained_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_runs": self.total_runs,
            "total_recalled": self.total_recalled,
            "total_deliverable": self.total_deliverable,
            "total_dropped": self.total_dropped,
            "conservation_exact": (
                self.total_recalled == self.total_deliverable + self.total_dropped
            ),
            "all_runs_conserved": self.all_runs_conserved,
            "recalled_unshipped_count": self.recalled_unshipped_count,
            "voucher_retained_count": self.voucher_retained_count,
            "dropped_by_category": dict(sorted(self.dropped_by_category.items())),
            "dropped_by_origin_hub": dict(sorted(self.dropped_by_origin_hub.items())),
            "runs": [r.to_dict() for r in self.runs],
        }


@dataclass(frozen=True)
class LedgerExportReceipt:
    export_path: str
    run_count: int
    drop_detail_count: int
    payload_sha256: str
    conservation_exact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "run_count": self.run_count,
            "drop_detail_count": self.drop_detail_count,
            "payload_sha256": self.payload_sha256,
            "conservation_exact": self.conservation_exact,
        }
