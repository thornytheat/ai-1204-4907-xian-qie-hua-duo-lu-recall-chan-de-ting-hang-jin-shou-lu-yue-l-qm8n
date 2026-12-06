"""SQLite WAL air route rule store with explicit priority arbitration and half-open window checks."""

from __future__ import annotations

import json
import time
from typing import Sequence

from ..core.coldchain_db import (
    ColdChainDatabase,
    compute_payload_digest,
    parse_iso_utc_epoch,
    to_iso_utc,
)
from .contracts import (
    ACTION_OPEN,
    ACTION_RESUME,
    ACTION_SEVERITY_ORDER,
    ACTION_SUSPEND,
    COMMAND_BATCH_UPSERT,
    COMMAND_CLEAR_RULES,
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
)

_FLIGHT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS flight_route_rules (
    rule_id TEXT PRIMARY KEY,
    origin_hub TEXT NOT NULL,
    dest_hub TEXT NOT NULL,
    action TEXT NOT NULL,
    priority INTEGER NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT NOT NULL,
    from_epoch REAL NOT NULL,
    to_epoch REAL NOT NULL,
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL,
    max_cartons_override INTEGER,
    schedule_version TEXT NOT NULL,
    command_seq INTEGER NOT NULL DEFAULT 0,
    issued_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ACTIVE'
);

CREATE INDEX IF NOT EXISTS idx_flight_route_pair
    ON flight_route_rules (origin_hub, dest_hub, from_epoch, to_epoch);

CREATE TABLE IF NOT EXISTS flight_schedule_binding (
    binding_key TEXT PRIMARY KEY,
    schedule_version TEXT NOT NULL,
    embargo_fingerprint TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flight_route_meta (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flight_route_change_log (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    command_type TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    expected_fingerprint TEXT,
    applied INTEGER NOT NULL,
    reject_reason TEXT,
    previous_fingerprint TEXT NOT NULL,
    resulting_fingerprint TEXT NOT NULL,
    command_seq INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_flight_change_rule
    ON flight_route_change_log (rule_id, change_id);
"""

_RULE_COLUMN_MIGRATIONS = {
    "command_seq": "ALTER TABLE flight_route_rules ADD COLUMN command_seq INTEGER NOT NULL DEFAULT 0",
    "issued_at": "ALTER TABLE flight_route_rules ADD COLUMN issued_at TEXT NOT NULL DEFAULT ''",
    "status": "ALTER TABLE flight_route_rules ADD COLUMN status TEXT NOT NULL DEFAULT 'ACTIVE'",
}


def is_in_half_open_window(ts_epoch: float, start_epoch: float, end_epoch: float) -> bool:
    """ guard: exact half-open [start, end) membership so adjacent windows never double-count."""
    return start_epoch <= ts_epoch < end_epoch


def _base_precedence_key(rule: FlightSuspensionRule) -> tuple[int, int, str]:
    """Explicit deterministic precedence key independent of insertion/input order."""
    return (
        -int(rule.priority),
        -ACTION_SEVERITY_ORDER.get(rule.action, 0),
        rule.rule_id,
    )


def arbitrate_matching_rules(
    origin_hub: str,
    dest_hub: str,
    as_of_ts: str,
    rules: Sequence[FlightSuspensionRule],
    *,
    route_fingerprint: str,
    bound_embargo_fingerprint: str,
) -> FlightRouteDecision:
    """ &  core arbiter: order-invariant rule precedence over [effective_from, effective_to).

    RESUME takeover guard: a resume command releases the route only when it was
    issued after (command_seq greater) and at equal-or-higher priority than every
    matched SUSPEND; a later-issued SUSPEND always re-suspends the route.
    """
    as_of_epoch = parse_iso_utc_epoch(as_of_ts)
    as_of_iso = to_iso_utc(as_of_epoch)
    o_hub = origin_hub.upper()
    d_hub = dest_hub.upper()

    matched: list[FlightSuspensionRule] = []
    for rule in rules:
        if rule.status != RULE_STATUS_ACTIVE:
            continue
        if rule.origin_hub.upper() != o_hub or rule.dest_hub.upper() != d_hub:
            continue
        start_ep = parse_iso_utc_epoch(rule.effective_from)
        end_ep = parse_iso_utc_epoch(rule.effective_to)
        if is_in_half_open_window(as_of_epoch, start_ep, end_ep):
            matched.append(rule)

    if not matched:
        return FlightRouteDecision(
            origin_hub=o_hub,
            dest_hub=d_hub,
            as_of_ts=as_of_iso,
            action=ACTION_OPEN,
            deliverable=True,
            winning_rule_id=None,
            reason_code="ROUTE_OPEN",
            reason_detail="Cold-chain air freight route operating normally",
            max_cartons_override=None,
            matched_rule_ids=(),
            conflict_report=None,
            route_fingerprint=route_fingerprint,
            bound_embargo_fingerprint=bound_embargo_fingerprint,
        )

    takeover_note: str | None = None
    resumes = [r for r in matched if r.action == ACTION_RESUME]
    if resumes:
        suspends = [r for r in matched if r.action == ACTION_SUSPEND]
        capacity = [r for r in matched if r.action not in (ACTION_SUSPEND, ACTION_RESUME)]
        best_resume = max(resumes, key=lambda r: (r.command_seq, int(r.priority), r.rule_id))
        blocking = [
            s
            for s in suspends
            if not (
                best_resume.command_seq > s.command_seq
                and int(best_resume.priority) >= int(s.priority)
            )
        ]
        if not blocking:
            pool = [best_resume, *capacity]
            taken_over = sorted(s.rule_id for s in suspends)
            if taken_over:
                takeover_note = (
                    f"RESUME {best_resume.rule_id} (seq={best_resume.command_seq}, "
                    f"p={best_resume.priority}) takes over suspension window(s): "
                    f"{', '.join(taken_over)}"
                )
        else:
            pool = [*suspends, *capacity]
            takeover_note = (
                f"RESUME {best_resume.rule_id} (seq={best_resume.command_seq}, "
                f"p={best_resume.priority}) cannot take over later/higher-priority "
                f"suspension(s): {', '.join(sorted(s.rule_id for s in blocking))}"
            )
    else:
        pool = list(matched)

    ranked_pool = sorted(pool, key=_base_precedence_key)
    winner = ranked_pool[0]
    remainder = sorted(
        (r for r in matched if r.rule_id != winner.rule_id),
        key=_base_precedence_key,
    )
    shadowed = tuple(r.rule_id for r in remainder)
    conflict_report: RouteRuleConflict | None = None
    if shadowed or takeover_note is not None:
        note_parts = [
            f"Resolved {len(matched)} concurrent rules by (priority DESC, severity DESC, rule_id ASC): "
            f"{winner.rule_id} [{winner.action}, p={winner.priority}]"
        ]
        if shadowed:
            note_parts.append(f"shadowed {', '.join(shadowed)}")
        if takeover_note:
            note_parts.append(takeover_note)
        conflict_report = RouteRuleConflict(
            origin_hub=o_hub,
            dest_hub=d_hub,
            as_of_ts=as_of_iso,
            winning_rule_id=winner.rule_id,
            winning_action=winner.action,
            winning_priority=winner.priority,
            shadowed_rule_ids=shadowed,
            conflict_note="; ".join(note_parts),
        )

    return FlightRouteDecision(
        origin_hub=o_hub,
        dest_hub=d_hub,
        as_of_ts=as_of_iso,
        action=winner.action,
        deliverable=(winner.action != ACTION_SUSPEND),
        winning_rule_id=winner.rule_id,
        reason_code=winner.reason_code,
        reason_detail=winner.reason_detail,
        max_cartons_override=winner.max_cartons_override,
        matched_rule_ids=(winner.rule_id, *shadowed),
        conflict_report=conflict_report,
        route_fingerprint=route_fingerprint,
        bound_embargo_fingerprint=bound_embargo_fingerprint,
    )


class FlightRouteRuleStore:
    """SQLite WAL repository for cold-chain flight suspension rules and active schedule binding."""

    def __init__(self, db: ColdChainDatabase) -> None:
        self._db = db
        self._db.execute_script(_FLIGHT_SCHEMA_SQL)
        self._ensure_rule_columns()

    def _ensure_rule_columns(self) -> None:
        with self._db.transaction() as conn:
            existing = {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(flight_route_rules)")
            }
            for column, ddl in _RULE_COLUMN_MIGRATIONS.items():
                if column not in existing:
                    conn.execute(ddl)

    # ------------------------------------------------------------------
    # schedule binding
    # ------------------------------------------------------------------
    def bind_schedule(self, schedule_version: str, embargo_fingerprint: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO flight_schedule_binding (binding_key, schedule_version, embargo_fingerprint)
                VALUES ('active', ?, ?)
                ON CONFLICT(binding_key) DO UPDATE SET
                    schedule_version=excluded.schedule_version,
                    embargo_fingerprint=excluded.embargo_fingerprint
                """,
                (schedule_version, embargo_fingerprint),
            )

    def get_binding(self) -> tuple[str, str]:
        row = self._db.fetch_one(
            "SELECT schedule_version, embargo_fingerprint FROM flight_schedule_binding WHERE binding_key='active'"
        )
        if row is None:
            return "unbound", "none"
        return str(row["schedule_version"]), str(row["embargo_fingerprint"])

    # ------------------------------------------------------------------
    # command sequence + change log helpers (single-connection variants)
    # ------------------------------------------------------------------
    def _next_command_seq(self, conn) -> int:
        """Monotonic issuance sequence; never below the max persisted rule sequence."""
        conn.execute(
            "INSERT INTO flight_route_meta (meta_key, meta_value) VALUES ('command_seq', '0') "
            "ON CONFLICT(meta_key) DO NOTHING"
        )
        conn.execute(
            """
            UPDATE flight_route_meta
            SET meta_value = CAST(
                MAX(
                    CAST(meta_value AS INTEGER),
                    COALESCE((SELECT MAX(command_seq) FROM flight_route_rules), 0)
                ) + 1 AS TEXT
            )
            WHERE meta_key = 'command_seq'
            """
        )
        row = conn.execute(
            "SELECT meta_value FROM flight_route_meta WHERE meta_key = 'command_seq'"
        ).fetchone()
        return int(row["meta_value"])

    def _compute_route_fingerprint_conn(self, conn) -> str:
        binding = conn.execute(
            "SELECT schedule_version, embargo_fingerprint FROM flight_schedule_binding WHERE binding_key='active'"
        ).fetchone()
        schedule_ver = str(binding["schedule_version"]) if binding else "unbound"
        embargo_fp = str(binding["embargo_fingerprint"]) if binding else "none"
        rows = conn.execute(
            """
            SELECT rule_id, origin_hub, dest_hub, action, priority,
                   from_epoch, to_epoch, reason_code, max_cartons_override, schedule_version,
                   command_seq, issued_at, status
            FROM flight_route_rules
            ORDER BY rule_id ASC
            """
        ).fetchall()
        return compute_payload_digest(
            {
                "schedule_version": schedule_ver,
                "bound_embargo_fingerprint": embargo_fp,
                "rules": [dict(r) for r in rows],
            }
        )[:20]

    def _append_change_log_conn(
        self,
        conn,
        *,
        command_type: str,
        rule_id: str,
        payload: dict,
        expected_fingerprint: str | None,
        applied: bool,
        reject_reason: str | None,
        previous_fingerprint: str,
        resulting_fingerprint: str,
        command_seq: int,
    ) -> int:
        cursor = conn.execute(
            """
            INSERT INTO flight_route_change_log (
                command_type, rule_id, payload_json, expected_fingerprint,
                applied, reject_reason, previous_fingerprint, resulting_fingerprint,
                command_seq, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                command_type,
                rule_id,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                expected_fingerprint,
                1 if applied else 0,
                reject_reason,
                previous_fingerprint,
                resulting_fingerprint,
                int(command_seq),
                to_iso_utc(time.time()),
            ),
        )
        return int(cursor.lastrowid)

    def _upsert_rule_conn(self, conn, rule: FlightSuspensionRule, command_seq: int) -> None:
        start_ep = parse_iso_utc_epoch(rule.effective_from)
        end_ep = parse_iso_utc_epoch(rule.effective_to)
        if start_ep >= end_ep:
            raise ValueError(
                f"Rule {rule.rule_id} must satisfy effective_from < effective_to"
            )
        seq = int(rule.command_seq) if rule.command_seq > 0 else command_seq
        conn.execute(
            """
            INSERT INTO flight_route_rules (
                rule_id, origin_hub, dest_hub, action, priority,
                effective_from, effective_to, from_epoch, to_epoch,
                reason_code, reason_detail, max_cartons_override, schedule_version,
                command_seq, issued_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rule_id) DO UPDATE SET
                origin_hub=excluded.origin_hub,
                dest_hub=excluded.dest_hub,
                action=excluded.action,
                priority=excluded.priority,
                effective_from=excluded.effective_from,
                effective_to=excluded.effective_to,
                from_epoch=excluded.from_epoch,
                to_epoch=excluded.to_epoch,
                reason_code=excluded.reason_code,
                reason_detail=excluded.reason_detail,
                max_cartons_override=excluded.max_cartons_override,
                schedule_version=excluded.schedule_version,
                command_seq=excluded.command_seq,
                issued_at=excluded.issued_at,
                status=excluded.status
            """,
            (
                rule.rule_id,
                rule.origin_hub.upper(),
                rule.dest_hub.upper(),
                rule.action,
                int(rule.priority),
                to_iso_utc(start_ep),
                to_iso_utc(end_ep),
                start_ep,
                end_ep,
                rule.reason_code,
                rule.reason_detail,
                rule.max_cartons_override,
                rule.schedule_version,
                seq,
                rule.issued_at or to_iso_utc(time.time()),
                RULE_STATUS_ACTIVE,
            ),
        )

    # ------------------------------------------------------------------
    # public mutation paths (every mutation is audit-logged)
    # ------------------------------------------------------------------
    def upsert_rules(self, rules: Sequence[FlightSuspensionRule]) -> str:
        with self._db.transaction() as conn:
            previous_fp = self._compute_route_fingerprint_conn(conn)
            seq = self._next_command_seq(conn)
            for rule in rules:
                self._upsert_rule_conn(conn, rule, seq)
            resulting_fp = self._compute_route_fingerprint_conn(conn)
            self._append_change_log_conn(
                conn,
                command_type=COMMAND_BATCH_UPSERT,
                rule_id=",".join(sorted(r.rule_id for r in rules)) or "-",
                payload={"rules": [r.to_dict() for r in rules]},
                expected_fingerprint=None,
                applied=True,
                reject_reason=None,
                previous_fingerprint=previous_fp,
                resulting_fingerprint=resulting_fp,
                command_seq=seq,
            )
        return resulting_fp

    def apply_command(self, command: RouteCommand) -> RouteCommandResult:
        """ guard: stale expected fingerprints never overwrite current route state; every
        command (applied or rejected) is preserved in the append-only change log."""
        target_rule_id = command.rule_id or (command.rule.rule_id if command.rule else "-")
        with self._db.transaction() as conn:
            previous_fp = self._compute_route_fingerprint_conn(conn)
            seq = self._next_command_seq(conn)
            payload = command.to_dict()

            if (
                command.expected_fingerprint is not None
                and command.expected_fingerprint != previous_fp
            ):
                change_id = self._append_change_log_conn(
                    conn,
                    command_type=command.command_type,
                    rule_id=target_rule_id,
                    payload=payload,
                    expected_fingerprint=command.expected_fingerprint,
                    applied=False,
                    reject_reason=REJECT_STALE_VERSION,
                    previous_fingerprint=previous_fp,
                    resulting_fingerprint=previous_fp,
                    command_seq=seq,
                )
                return RouteCommandResult(
                    change_id=change_id,
                    command_type=command.command_type,
                    rule_id=target_rule_id,
                    accepted=False,
                    reject_reason=REJECT_STALE_VERSION,
                    previous_fingerprint=previous_fp,
                    resulting_fingerprint=previous_fp,
                    command_seq=seq,
                )

            reject_reason: str | None = None
            if command.command_type == COMMAND_UPSERT_RULE:
                assert command.rule is not None
                issued = command.rule
                if command.issued_at and not issued.issued_at:
                    issued = FlightSuspensionRule.from_dict(
                        {**issued.to_dict(), "issued_at": command.issued_at}
                    )
                self._upsert_rule_conn(conn, issued, seq)
            elif command.command_type == COMMAND_WITHDRAW_RULE:
                row = conn.execute(
                    "SELECT status FROM flight_route_rules WHERE rule_id = ?",
                    (target_rule_id,),
                ).fetchone()
                if row is None or str(row["status"]) != RULE_STATUS_ACTIVE:
                    reject_reason = REJECT_RULE_NOT_FOUND
                else:
                    conn.execute(
                        "UPDATE flight_route_rules SET status = ? WHERE rule_id = ?",
                        (RULE_STATUS_WITHDRAWN, target_rule_id),
                    )
            else:
                raise ValueError(f"Unsupported route command_type: {command.command_type}")

            resulting_fp = self._compute_route_fingerprint_conn(conn)
            applied = reject_reason is None
            if not applied:
                resulting_fp = previous_fp
            change_id = self._append_change_log_conn(
                conn,
                command_type=command.command_type,
                rule_id=target_rule_id,
                payload=payload,
                expected_fingerprint=command.expected_fingerprint,
                applied=applied,
                reject_reason=reject_reason,
                previous_fingerprint=previous_fp,
                resulting_fingerprint=resulting_fp,
                command_seq=seq,
            )
        return RouteCommandResult(
            change_id=change_id,
            command_type=command.command_type,
            rule_id=target_rule_id,
            accepted=applied,
            reject_reason=reject_reason,
            previous_fingerprint=previous_fp,
            resulting_fingerprint=resulting_fp,
            command_seq=seq,
        )

    def clear_rules(self) -> str:
        with self._db.transaction() as conn:
            previous_fp = self._compute_route_fingerprint_conn(conn)
            seq = self._next_command_seq(conn)
            conn.execute("DELETE FROM flight_route_rules")
            resulting_fp = self._compute_route_fingerprint_conn(conn)
            self._append_change_log_conn(
                conn,
                command_type=COMMAND_CLEAR_RULES,
                rule_id="-",
                payload={},
                expected_fingerprint=None,
                applied=True,
                reject_reason=None,
                previous_fingerprint=previous_fp,
                resulting_fingerprint=resulting_fp,
                command_seq=seq,
            )
        return resulting_fp

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def list_rules(
        self,
        origin_hub: str | None = None,
        dest_hub: str | None = None,
        *,
        include_withdrawn: bool = False,
    ) -> list[FlightSuspensionRule]:
        status_filter = "" if include_withdrawn else "AND status = 'ACTIVE'"
        if origin_hub and dest_hub:
            rows = self._db.fetch_all(
                f"""
                SELECT * FROM flight_route_rules
                WHERE origin_hub = ? AND dest_hub = ? {status_filter}
                ORDER BY priority DESC, rule_id ASC
                """,
                (origin_hub.upper(), dest_hub.upper()),
            )
        else:
            rows = self._db.fetch_all(
                f"""
                SELECT * FROM flight_route_rules
                WHERE 1=1 {status_filter}
                ORDER BY origin_hub ASC, dest_hub ASC, priority DESC, rule_id ASC
                """
            )
        return [FlightSuspensionRule.from_dict(r) for r in rows]

    def list_change_log(self, rule_id: str | None = None) -> list[RouteChangeRecord]:
        if rule_id:
            rows = self._db.fetch_all(
                "SELECT * FROM flight_route_change_log WHERE rule_id = ? ORDER BY change_id ASC",
                (rule_id,),
            )
        else:
            rows = self._db.fetch_all(
                "SELECT * FROM flight_route_change_log ORDER BY change_id ASC"
            )
        return [
            RouteChangeRecord(
                change_id=int(r["change_id"]),
                command_type=str(r["command_type"]),
                rule_id=str(r["rule_id"]),
                payload_json=str(r["payload_json"]),
                expected_fingerprint=(
                    str(r["expected_fingerprint"])
                    if r["expected_fingerprint"] is not None
                    else None
                ),
                applied=bool(r["applied"]),
                reject_reason=(
                    str(r["reject_reason"]) if r["reject_reason"] is not None else None
                ),
                previous_fingerprint=str(r["previous_fingerprint"]),
                resulting_fingerprint=str(r["resulting_fingerprint"]),
                command_seq=int(r["command_seq"]),
                recorded_at=str(r["recorded_at"]),
            )
            for r in rows
        ]

    def read_snapshot(
        self,
        pairs: Sequence[tuple[str, str]],
    ) -> tuple[str, str, dict[tuple[str, str], list[FlightSuspensionRule]]]:
        """Single-transaction read so one sourcing run sees one consistent route state."""
        normalized = sorted({(o.upper(), d.upper()) for o, d in pairs})
        with self._db.transaction() as conn:
            binding = conn.execute(
                "SELECT schedule_version, embargo_fingerprint FROM flight_schedule_binding WHERE binding_key='active'"
            ).fetchone()
            embargo_fp = str(binding["embargo_fingerprint"]) if binding else "none"
            route_fp = self._compute_route_fingerprint_conn(conn)
            rules_by_pair: dict[tuple[str, str], list[FlightSuspensionRule]] = {}
            for origin, dest in normalized:
                rows = conn.execute(
                    """
                    SELECT * FROM flight_route_rules
                    WHERE origin_hub = ? AND dest_hub = ? AND status = 'ACTIVE'
                    ORDER BY priority DESC, rule_id ASC
                    """,
                    (origin, dest),
                ).fetchall()
                rules_by_pair[(origin, dest)] = [
                    FlightSuspensionRule.from_dict(dict(r)) for r in rows
                ]
        return route_fp, embargo_fp, rules_by_pair

    def compute_route_fingerprint(self) -> str:
        with self._db.transaction() as conn:
            return self._compute_route_fingerprint_conn(conn)
