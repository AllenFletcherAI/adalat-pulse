"""Deterministic SQLite persistence layer for Adalat-Pulse.

Supports append-only telemetry snapshots, incident tracking, certified golden standard profiles,
and technician interview interaction history.
"""

import os
import sqlite3
import json
import time
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from src.config import settings
from src.models import (
    TelemetryReportRequest,
    EvaluationResult,
    Verdict,
    StateCode,
    CourtroomTier,
    GoldenBaselineProfile,
)


def get_db_path() -> str:
    """Extracts filesystem path from SQLite database URL and ensures parent directory exists."""
    db_url = settings.DATABASE_URL
    if db_url.startswith("sqlite:///"):
        path_str = db_url.replace("sqlite:///", "")
    else:
        path_str = "data/adalat_pulse.db"

    path = Path(path_str).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def get_connection() -> sqlite3.Connection:
    """Returns a SQLite connection configured with WAL mode and row factory."""
    db_path = get_db_path()
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    """Initializes tables, seed profiles, and indexes."""
    with get_connection() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS telemetry_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            courtroom_id TEXT NOT NULL,
            state TEXT NOT NULL,
            bench_name TEXT NOT NULL,
            latency_ms REAL NOT NULL,
            jitter_ms REAL NOT NULL,
            packet_loss_pct REAL NOT NULL,
            ws_rtt_ms REAL NOT NULL,
            mic_sample_rate_hz INTEGER NOT NULL,
            snr_db REAL NOT NULL,
            mic_device_name TEXT,
            verdict TEXT NOT NULL,
            can_start_session INTEGER NOT NULL,
            reasons TEXT,
            incident_id TEXT,
            golden_profile_id TEXT,
            alignment_pct REAL,
            airtable_synced INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_telemetry_courtroom ON telemetry_snapshots(courtroom_id);
        CREATE INDEX IF NOT EXISTS idx_telemetry_state ON telemetry_snapshots(state);
        CREATE INDEX IF NOT EXISTS idx_telemetry_created ON telemetry_snapshots(created_at DESC);

        CREATE TABLE IF NOT EXISTS incidents (
            id TEXT PRIMARY KEY,
            courtroom_id TEXT NOT NULL,
            state TEXT NOT NULL,
            severity TEXT NOT NULL,
            verdict TEXT NOT NULL,
            title TEXT NOT NULL,
            details TEXT NOT NULL,
            slack_status TEXT,
            linear_status TEXT,
            linear_issue_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_incidents_created ON incidents(created_at DESC);

        CREATE TABLE IF NOT EXISTS golden_profiles (
            profile_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            courtroom_tier TEXT NOT NULL,
            target_latency_ms REAL NOT NULL,
            target_packet_loss_pct REAL NOT NULL,
            target_jitter_ms REAL NOT NULL,
            target_ws_rtt_ms REAL NOT NULL,
            target_snr_db REAL NOT NULL,
            required_sample_rate_hz INTEGER NOT NULL,
            hardware_stack TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS diagnostic_interviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            courtroom_id TEXT NOT NULL,
            question_id TEXT NOT NULL,
            selected_option TEXT NOT NULL,
            remediation_applied INTEGER NOT NULL,
            result_verdict TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS operators (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            token_sha256 TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL CHECK (role IN ('operator', 'admin')),
            states TEXT NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- Append-only record of operator writes. Triggers block UPDATE and DELETE.
        -- Guarantee is app-level: it does not stop DROP TABLE or direct file edits.
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            operator_id INTEGER,
            action TEXT NOT NULL,
            courtroom_id TEXT,
            state TEXT,
            detail_json TEXT
        );
        CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
        BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
        BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

        -- Durable delivery queue for Slack, Linear and Airtable (at-least-once).
        -- Rows commit in the same transaction as the snapshot/incident that created them.
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK (kind IN ('slack', 'linear', 'airtable')),
            dedupe_key TEXT NOT NULL UNIQUE,
            critical INTEGER NOT NULL DEFAULT 0,
            incident_id TEXT,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'IN_FLIGHT', 'DONE', 'FAILED', 'SKIPPED')),
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at REAL NOT NULL,
            locked_until REAL,
            external_id TEXT,
            last_error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status, next_attempt_at);

        CREATE TABLE IF NOT EXISTS airtable_sync_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            synced_count INTEGER NOT NULL,
            status TEXT NOT NULL,
            details TEXT,
            synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # Ensure schema migrations for existing local databases
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(telemetry_snapshots)")
        columns = [row[1] for row in cursor.fetchall()]
        if "golden_profile_id" not in columns:
            conn.execute("ALTER TABLE telemetry_snapshots ADD COLUMN golden_profile_id TEXT")
        if "alignment_pct" not in columns:
            conn.execute("ALTER TABLE telemetry_snapshots ADD COLUMN alignment_pct REAL")

        # Seed Level 4 Golden Profiles if not already present
        conn.execute("""
        INSERT OR IGNORE INTO golden_profiles (
            profile_id, title, courtroom_tier,
            target_latency_ms, target_packet_loss_pct, target_jitter_ms, target_ws_rtt_ms,
            target_snr_db, required_sample_rate_hz, hardware_stack
        ) VALUES 
        (
            'GOLDEN-HC-FIBER',
            'High Court Dedicated Leased Line Benchmark',
            'HIGH_COURT',
            35.0, 0.0, 4.0, 45.0,
            28.0, 48000,
            'Dedicated 1 Gbps Leased Line + Shure MX393 Boundary Microphones'
        ),
        (
            'GOLDEN-DC-HYBRID',
            'District Court Civil Bench Dual-ISP Benchmark',
            'DISTRICT_COURT',
            70.0, 0.2, 8.0, 80.0,
            22.0, 16000,
            'Dual 100 Mbps Broadband (BSNL + Airtel) + Digital Desktop Array'
        ),
        (
            'GOLDEN-TL-EDGE',
            'Rural Taluka Sub-Division Edge 4G Benchmark',
            'TALUKA_COURT',
            110.0, 0.5, 14.0, 120.0,
            18.0, 16000,
            'Bonded Cellular Dongles (Jio + Airtel) + Directional Noise-Canceling Mic'
        )
        """)

        # Purge legacy non-partner state records and mislabeled test rows
        valid_states = ("AP", "BR", "DL", "HR", "KA", "KL", "MP", "OD", "PB", "RJ", "SK")
        placeholders = ",".join("?" for _ in valid_states)
        conn.execute(
            f"DELETE FROM telemetry_snapshots WHERE state NOT IN ({placeholders}) OR substr(courtroom_id, 1, 2) != state OR courtroom_id = 'DL-DC-PAT02'",
            valid_states,
        )
        conn.execute(
            f"DELETE FROM incidents WHERE state NOT IN ({placeholders}) OR substr(courtroom_id, 1, 2) != state",
            valid_states,
        )

        # WHY: demo rows (fake Slack/Linear receipts) must never appear in a real deployment.
        if settings.SEED_DEMO_DATA:
            # Seed Baseline Telemetry Snapshots
            cursor = conn.execute("SELECT COUNT(*) FROM telemetry_snapshots WHERE courtroom_id = 'RJ-DC-JPR02'")
            if cursor.fetchone()[0] == 0:
                conn.execute("""
                INSERT INTO telemetry_snapshots (
                    courtroom_id, state, bench_name,
                    latency_ms, jitter_ms, packet_loss_pct, ws_rtt_ms,
                    mic_sample_rate_hz, snr_db, mic_device_name,
                    verdict, can_start_session, reasons, incident_id,
                    golden_profile_id, alignment_pct, airtable_synced
                ) VALUES
                ('DL-HC-CRT04', 'DL', 'Delhi High Court Bench 04 (Civil Division)', 35.0, 4.0, 0.0, 42.0, 16000, 28.0, 'Shure MX393 Judicial Boundary Mic', 'OPTIMAL', 1, '[]', NULL, 'GOLDEN-HC-FIBER', 96.5, 1),
                ('KA-HC-BLR02', 'KA', 'Karnataka High Court Bench 02 (Commercial Division)', 38.0, 4.2, 0.0, 44.0, 16000, 26.5, 'Judicial DSP Line-Out (Biamp Tesira)', 'OPTIMAL', 1, '[]', NULL, 'GOLDEN-HC-FIBER', 95.0, 1),
                ('RJ-DC-JPR02', 'RJ', 'Jaipur District Court Room 02', 395.0, 45.0, 4.2, 410.0, 16000, 19.5, 'Shure MX393 Judicial Boundary Mic', 'CRITICAL', 0, '["PACKET_LOSS_CRITICAL", "LATENCY_EXCEEDED"]', 'INC-RJ-RJ-DC-JPR02-261122-143731', 'GOLDEN-DC-HYBRID', 42.0, 1)
                """)

            if conn.execute("SELECT COUNT(*) FROM telemetry_snapshots WHERE courtroom_id = 'BR-HC-PAT01'").fetchone()[0] == 0:
                conn.execute("""
                INSERT INTO telemetry_snapshots (
                    courtroom_id, state, bench_name,
                    latency_ms, jitter_ms, packet_loss_pct, ws_rtt_ms,
                    mic_sample_rate_hz, snr_db, mic_device_name,
                    verdict, can_start_session, reasons, incident_id,
                    golden_profile_id, alignment_pct, airtable_synced
                ) VALUES
                ('BR-HC-PAT01', 'BR', 'Patna High Court Bench 01 (Civil & Constitutional)', 62.0, 6.8, 0.1, 70.0, 16000, 24.5, 'Shure MX393 Judicial Boundary Mic', 'OPTIMAL', 1, '[]', NULL, 'GOLDEN-HC-FIBER', 93.0, 1)
                """)

            # Seed Baseline Incidents if table is empty
            cursor = conn.execute("SELECT COUNT(*) FROM incidents WHERE id = 'INC-RJ-RJ-DC-JPR02-261122-143731'")
            if cursor.fetchone()[0] == 0:
                conn.execute("""
                INSERT INTO incidents (
                    id, courtroom_id, state, severity, verdict,
                    title, details, slack_status, linear_status, linear_issue_id
                ) VALUES
                ('INC-RJ-RJ-DC-JPR02-261122-143731', 'RJ-DC-JPR02', 'RJ', 'CRITICAL', 'CRITICAL',
                 '[Courtroom P0 Alert] RJ-DC-JPR02 (RJ) - Pre-Flight Diagnostic Failed',
                 'Packet loss of 4.2% exceeds critical limit of 2.0%. Koyal ASR WebSocket drops live Indic speech frames.',
                 'DELIVERED', 'CREATED_ALL-7', 'ALL-7'),
                ('INC-KA-HC-BLR02-261122-114219', 'KA-HC-BLR02', 'KA', 'DEGRADED', 'DEGRADED',
                 '[Quality Warning] KA-HC-BLR02 (KA) - High Room Ambient Noise',
                 'Acoustic room SNR dropped to 17.5 dB due to ceiling fans. Micro-interview triggered remediation.',
                 'DELIVERED', 'CLOSED_ALL-8', 'ALL-8')
                """)

            if conn.execute("SELECT COUNT(*) FROM incidents WHERE id = 'INC-MP-HC-JBP01-261122-131405'").fetchone()[0] == 0:
                conn.execute("""
                INSERT INTO incidents (
                    id, courtroom_id, state, severity, verdict,
                    title, details, slack_status, linear_status, linear_issue_id
                ) VALUES
                ('INC-MP-HC-JBP01-261122-131405', 'MP-HC-JBP01', 'MP', 'DEGRADED', 'DEGRADED',
                 '[Courtroom Alert] MP-HC-JBP01 (MP) - High Network Jitter Resolved',
                 'Network jitter reached 34.0ms on secondary ISP. Auto-routed to dedicated leased line.',
                 'DELIVERED', 'RESOLVED_ALL-6', 'ALL-6')
                """)
        conn.commit()


def save_telemetry_snapshot(
    report: TelemetryReportRequest,
    evaluation: EvaluationResult,
    incident_id: Optional[str] = None,
    operator_id: Optional[int] = None,
    action: str = "telemetry.report",
    incident: Optional[Dict[str, Any]] = None,
    outbox_rows: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Saves a courtroom diagnostic report with golden alignment to SQLite.

    The incident, the outbox rows and the audit row commit in the same transaction
    as the snapshot, so a crash can never keep the report but lose its alert.
    """
    with get_connection() as conn:
        if incident:
            _insert_incident(conn, **incident)
        alignment_pct = (
            evaluation.golden_alignment.alignment_pct
            if evaluation.golden_alignment else None
        )
        cursor = conn.execute(
            """
            INSERT INTO telemetry_snapshots (
                courtroom_id, state, bench_name,
                latency_ms, jitter_ms, packet_loss_pct, ws_rtt_ms,
                mic_sample_rate_hz, snr_db, mic_device_name,
                verdict, can_start_session, reasons, incident_id,
                golden_profile_id, alignment_pct
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report.courtroom_id,
                report.state.value,
                report.bench_name,
                report.network.latency_ms,
                report.network.jitter_ms,
                report.network.packet_loss_pct,
                report.network.ws_rtt_ms,
                report.hardware.mic_sample_rate_hz,
                report.hardware.snr_db,
                report.hardware.mic_device_name,
                evaluation.verdict.value,
                1 if evaluation.can_start_session else 0,
                json.dumps(evaluation.reason_codes),
                incident_id,
                report.golden_profile_id,
                alignment_pct
            )
        )
        snapshot_id = cursor.lastrowid or 0
        write_audit(
            conn, operator_id, action, report.courtroom_id, report.state.value,
            {"snapshot_id": snapshot_id, "verdict": evaluation.verdict.value, "incident_id": incident_id},
        )
        for row in outbox_rows or []:
            enqueue_outbox(conn, **row)
        conn.commit()
        return snapshot_id


def get_latest_courtrooms() -> List[Dict[str, Any]]:
    """Returns the most recent diagnostic snapshot for every active courtroom."""
    with get_connection() as conn:
        cursor = conn.execute("""
            SELECT 
                t.courtroom_id,
                t.state,
                t.bench_name,
                t.verdict,
                t.latency_ms,
                t.packet_loss_pct,
                t.snr_db,
                t.can_start_session,
                t.incident_id,
                t.golden_profile_id,
                t.alignment_pct,
                t.created_at as last_ping
            FROM telemetry_snapshots t
            INNER JOIN (
                SELECT courtroom_id, MAX(id) as max_id
                FROM telemetry_snapshots
                GROUP BY courtroom_id
            ) latest ON t.id = latest.max_id
            ORDER BY t.created_at DESC
        """)
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def get_courtroom_history(courtroom_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Returns time-series telemetry records for a single courtroom."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            SELECT 
                id, courtroom_id, state, bench_name,
                latency_ms, jitter_ms, packet_loss_pct, ws_rtt_ms,
                mic_sample_rate_hz, snr_db, verdict, can_start_session,
                reasons, incident_id, golden_profile_id, alignment_pct, created_at
            FROM telemetry_snapshots
            WHERE courtroom_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (courtroom_id.upper(), limit)
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def get_golden_profiles() -> List[Dict[str, Any]]:
    """Retrieves all certified golden standard baseline profiles."""
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM golden_profiles ORDER BY target_latency_ms ASC")
        return [dict(row) for row in cursor.fetchall()]


def get_golden_profile(profile_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves a single golden profile by ID."""
    with get_connection() as conn:
        cursor = conn.execute("SELECT * FROM golden_profiles WHERE profile_id = ?", (profile_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def save_interview_interaction(
    courtroom_id: str,
    question_id: str,
    selected_option: str,
    remediation_applied: bool,
    result_verdict: str
) -> None:
    """Persists a technician diagnostic interview response."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO diagnostic_interviews (
                courtroom_id, question_id, selected_option,
                remediation_applied, result_verdict
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                courtroom_id.upper(),
                question_id,
                selected_option,
                1 if remediation_applied else 0,
                result_verdict
            )
        )
        conn.commit()


def get_courtroom_interviews(courtroom_id: str) -> List[Dict[str, Any]]:
    """Retrieves historical diagnostic interview interactions for a courtroom."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            SELECT id, courtroom_id, question_id, selected_option,
                   remediation_applied, result_verdict, created_at
            FROM diagnostic_interviews
            WHERE courtroom_id = ?
            ORDER BY created_at DESC
            """,
            (courtroom_id.upper(),)
        )
        return [dict(row) for row in cursor.fetchall()]


def save_incident(
    incident_id: str,
    courtroom_id: str,
    state: str,
    severity: str,
    verdict: str,
    title: str,
    details: str,
    slack_status: str,
    linear_status: str,
    linear_issue_id: Optional[str] = None
) -> None:
    """Persists an incident report generated from a critical diagnostic breach."""
    with get_connection() as conn:
        _insert_incident(conn, incident_id, courtroom_id, state, severity, verdict, title, details,
                         slack_status, linear_status, linear_issue_id)
        conn.commit()


def _insert_incident(
    conn: sqlite3.Connection,
    incident_id: str,
    courtroom_id: str,
    state: str,
    severity: str,
    verdict: str,
    title: str,
    details: str,
    slack_status: str,
    linear_status: str,
    linear_issue_id: Optional[str] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO incidents (
            id, courtroom_id, state, severity, verdict,
            title, details, slack_status, linear_status, linear_issue_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (incident_id, courtroom_id, state, severity, verdict,
         title, details, slack_status, linear_status, linear_issue_id),
    )


# ---------------------------------------------------------------------------
# Outbox (durable delivery queue). Single uvicorn process only: the claim lease
# guards against a crashed worker, not against two live workers.
# ---------------------------------------------------------------------------
OUTBOX_LEASE_SECONDS = 60.0  # longer than any single HTTP timeout


def enqueue_outbox(
    conn: sqlite3.Connection,
    kind: str,
    dedupe_key: str,
    payload: Dict[str, Any],
    critical: bool = False,
    incident_id: Optional[str] = None,
    status: str = "PENDING",
) -> None:
    """Adds a delivery row on the caller's connection.

    A repeated key (Airtable: one row per courtroom) replaces the payload and re-arms the row,
    so only the newest snapshot is sent. Clearing locked_until voids any in-flight lease.
    """
    now = time.time()
    conn.execute(
        """
        INSERT INTO outbox (kind, dedupe_key, critical, incident_id, payload_json, status,
                            next_attempt_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedupe_key) DO UPDATE SET
            payload_json = excluded.payload_json, status = excluded.status, attempts = 0,
            next_attempt_at = excluded.next_attempt_at, locked_until = NULL,
            last_error = NULL, updated_at = excluded.updated_at
        """,
        (kind, dedupe_key, 1 if critical else 0, incident_id, json.dumps(payload), status, now, now, now),
    )


def enqueue_outbox_rows(rows: List[Dict[str, Any]]) -> int:
    """Enqueues rows in one transaction (used by the bulk Airtable sync)."""
    with get_connection() as conn:
        for row in rows:
            enqueue_outbox(conn, **row)
        conn.commit()
    return len(rows)


def claim_outbox_rows(limit: int = 20) -> List[Dict[str, Any]]:
    """Atomically leases due rows: PENDING and due, or IN_FLIGHT with an expired lease.

    Returns the rows with their lease value; finish_outbox_row must present it.
    """
    now = time.time()
    lease = now + OUTBOX_LEASE_SECONDS
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = [dict(r) for r in conn.execute(
            """
            SELECT * FROM outbox
            WHERE (status = 'PENDING' AND next_attempt_at <= ?)
               OR (status = 'IN_FLIGHT' AND locked_until < ?)
            ORDER BY critical DESC, id LIMIT ?
            """,
            (now, now, limit),
        ).fetchall()]
        for r in rows:
            conn.execute(
                "UPDATE outbox SET status = 'IN_FLIGHT', locked_until = ?, updated_at = ? WHERE id = ?",
                (lease, now, r["id"]),
            )
            r["was_in_flight"] = r["status"] == "IN_FLIGHT"
            r["locked_until"] = lease
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_outbox_row(
    row: Dict[str, Any],
    status: str,
    next_attempt_at: Optional[float] = None,
    external_id: Optional[str] = None,
    last_error: Optional[str] = None,
    incident_field: Optional[str] = None,
    incident_value: Optional[str] = None,
) -> bool:
    """Records a delivery outcome if this worker still holds the lease.

    Optionally mirrors the outcome onto the incident (slack_status / linear_status).
    Returns False when the lease was voided by a newer enqueue.
    """
    now = time.time()
    with get_connection() as conn:
        cur = conn.execute(
            """
            UPDATE outbox SET status = ?, next_attempt_at = COALESCE(?, next_attempt_at),
                   attempts = attempts + CASE WHEN ? = 'DONE' THEN 0 ELSE 1 END,
                   external_id = COALESCE(?, external_id), last_error = ?, locked_until = NULL,
                   updated_at = ?
            WHERE id = ? AND status = 'IN_FLIGHT' AND locked_until = ?
            """,
            (status, next_attempt_at, status, external_id, last_error, now, row["id"], row["locked_until"]),
        )
        if cur.rowcount and incident_field in ("slack_status", "linear_status") and row.get("incident_id"):
            conn.execute(f"UPDATE incidents SET {incident_field} = ? WHERE id = ?", (incident_value, row["incident_id"]))
            if incident_field == "linear_status" and external_id:
                conn.execute("UPDATE incidents SET linear_issue_id = ? WHERE id = ?", (external_id, row["incident_id"]))
        conn.commit()
        return cur.rowcount > 0


def count_overdue_critical_outbox(older_than_seconds: float = 300.0) -> int:
    """CRITICAL alerts still undelivered after the given age."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE critical = 1 AND status IN ('PENDING', 'IN_FLIGHT') AND created_at < ?",
            (time.time() - older_than_seconds,),
        ).fetchone()[0]


def get_recent_incidents(limit: int = 20) -> List[Dict[str, Any]]:
    """Retrieves the most recent incident reports."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            SELECT id, courtroom_id, state, severity, verdict, title, details,
                   slack_status, linear_status, linear_issue_id, created_at
            FROM incidents
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,)
        )
        rows = cursor.fetchall()
        return [dict(row) for row in rows]


def log_airtable_sync(synced_count: int, status: str, details: str = "") -> None:
    """Logs an Airtable partner base synchronization execution."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO airtable_sync_logs (synced_count, status, details)
            VALUES (?, ?, ?)
            """,
            (synced_count, status, details)
        )
        conn.commit()


def mark_airtable_synced(snapshot_ids: List[int]) -> None:
    """Marks telemetry snapshots as successfully synced to Airtable."""
    if not snapshot_ids:
        return
    with get_connection() as conn:
        placeholders = ",".join("?" for _ in snapshot_ids)
        conn.execute(
            f"UPDATE telemetry_snapshots SET airtable_synced = 1 WHERE id IN ({placeholders})",
            snapshot_ids
        )
        conn.commit()


# Auto-initialize on module load
try:
    init_db()
except Exception:
    pass


def write_audit(
    conn: sqlite3.Connection,
    operator_id: Optional[int],
    action: str,
    courtroom_id: Optional[str] = None,
    state: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """Appends one audit row on the caller's connection, so it commits with the caller's write.

    Never pass tokens, hashes, or request bodies in detail.
    """
    conn.execute(
        "INSERT INTO audit_log (operator_id, action, courtroom_id, state, detail_json) VALUES (?, ?, ?, ?, ?)",
        (operator_id, action, courtroom_id, state, json.dumps(detail) if detail else None),
    )


def record_audit(operator_id: Optional[int], action: str, detail: Optional[Dict[str, Any]] = None) -> None:
    """Appends a standalone audit row (for writes that touch no other local table)."""
    with get_connection() as conn:
        write_audit(conn, operator_id, action, detail=detail)
        conn.commit()


def get_audit_log(limit: int = 100) -> List[Dict[str, Any]]:
    """Returns the newest audit rows first."""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def insert_operator(name: str, role: str, states_csv: str, token_sha256: str) -> int:
    """Stores a new operator. Only the SHA-256 hash of the token is persisted."""
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO operators (name, role, states, token_sha256) VALUES (?, ?, ?, ?)",
            (name, role, states_csv, token_sha256),
        )
        operator_id = int(cursor.lastrowid)
        write_audit(conn, None, "operator.create", detail={"operator_id": operator_id, "role": role, "states": states_csv})
        return operator_id


def get_active_operator_by_hash(token_sha256: str) -> Optional[Dict[str, Any]]:
    """Returns the non-revoked operator that owns this token hash, or None."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, role, states FROM operators WHERE token_sha256 = ? AND revoked = 0",
            (token_sha256,),
        ).fetchone()
        return dict(row) if row else None


def list_operators() -> List[Dict[str, Any]]:
    """Lists operators without token hashes."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, name, role, states, revoked, created_at FROM operators ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def revoke_operator(operator_id: int) -> bool:
    """Revokes an operator token. Returns True if a row changed."""
    with get_connection() as conn:
        cursor = conn.execute("UPDATE operators SET revoked = 1 WHERE id = ? AND revoked = 0", (operator_id,))
        if cursor.rowcount > 0:
            write_audit(conn, None, "operator.revoke", detail={"operator_id": operator_id})
        return cursor.rowcount > 0
