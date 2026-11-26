"""FastAPI REST Gateway & Real-Time WebSocket Probe for Adalat-Pulse."""

import os
import json
import time
import asyncio
import random
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import List, Dict, Any, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from src.config import settings
from src.models import (
    TelemetryReportRequest,
    TelemetryResponse,
    EvaluationResult,
    Verdict,
    StateCode,
    CourtroomStatusSummary,
    FleetStatusOverview,
    RegionalStats,
    InterviewResponseRequest,
    GoldenBaselineProfile,
)
from src.database import (
    init_db,
    save_telemetry_snapshot,
    get_latest_courtrooms,
    get_courtroom_history,
    get_recent_incidents,
    get_courtroom_history,
    get_golden_profiles,
    get_golden_profile,
    save_interview_interaction,
    get_courtroom_interviews,
)
from src.evaluator import evaluate_telemetry
from src.alerts import dispatch_critical_incident
from src.airtable_sync import sync_courtroom_to_airtable, sync_all_active_courtrooms


# Map 11 verified Adalat AI partner state codes to human-readable Indian state names
STATE_NAMES: Dict[str, str] = {
    "AP": "Andhra Pradesh",
    "BR": "Bihar",
    "DL": "Delhi",
    "HR": "Haryana",
    "KA": "Karnataka",
    "KL": "Kerala",
    "MP": "Madhya Pradesh",
    "OD": "Odisha",
    "PB": "Punjab",
    "RJ": "Rajasthan",
    "SK": "Sikkim",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initializes SQLite database schema on startup."""
    init_db()
    yield


app = FastAPI(
    title="Adalat-Pulse Telemetry Gateway",
    description="Edge-ready Courtroom Pre-Flight Diagnostic & Deployment Telemetry Gateway for Adalat AI",
    version="1.0.0",
    lifespan=lifespan,
)

# Enable CORS for local client and web dashboard interactions
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static web dashboard assets
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.api_route("/", methods=["GET", "HEAD"], response_class=FileResponse)
async def serve_dashboard():
    """Serves the single-page operational control dashboard."""
    index_path = os.path.join(static_dir, "index.html")
    if os.path.isfile(index_path):
        return FileResponse(index_path)
    return JSONResponse({"message": "Adalat-Pulse Gateway Active. Dashboard index.html not yet installed."})


@app.websocket("/ws/probe")
async def websocket_telemetry_probe(websocket: WebSocket):
    """Real-time WebSocket ping/pong probe to measure actual courtroom network latency and jitter.

    Accepts optional courtroom_id query param so active persistent router faults in SQLite
    manifest at the real transport layer (delayed async echo and dropped packets) without
    client-side hardcoded overrides.
    """
    await websocket.accept()
    courtroom_id = (websocket.query_params.get("courtroom_id") or "").strip().upper()
    fault_latency_ms = 0.0
    fault_jitter_ms = 0.0
    fault_drop_rate = 0.0

    if courtroom_id:
        try:
            hist = get_courtroom_history(courtroom_id, limit=1)
            if hist:
                latest = hist[0]
                if latest.get("verdict") == "CRITICAL":
                    lat_val = float(latest.get("latency_ms") or 0.0)
                    loss_val = float(latest.get("packet_loss_pct") or 0.0)
                    jit_val = float(latest.get("jitter_ms") or 12.0)
                    if lat_val >= 180.0 or loss_val >= 2.0:
                        fault_latency_ms = max(lat_val, 350.0) if lat_val >= 180.0 else 45.0
                        fault_jitter_ms = min(max(jit_val, 8.0), 60.0)
                        fault_drop_rate = min(max(loss_val / 100.0, 0.03), 0.12) if loss_val >= 2.0 else 0.0
        except Exception:
            pass

    send_lock = asyncio.Lock()
    pending_tasks: set[asyncio.Task] = set()
    rng = random.Random()

    async def send_delayed_pong(seq_num: int, client_ts_val: Any):
        # WHY: Run per-frame fault delay concurrently so a 50-packet 10Hz burst finishes in ~5.4s
        # instead of serializing delays across all queued pings.
        try:
            if fault_drop_rate > 0.0:
                drop_stride = max(10, int(round(1.0 / fault_drop_rate)))
                if seq_num > 0 and (seq_num % drop_stride == (drop_stride // 2)):
                    return

            if fault_latency_ms > 0.0:
                jitter_offset = rng.uniform(-fault_jitter_ms * 0.45, fault_jitter_ms * 0.45)
                delay_s = max(0.02, (fault_latency_ms + jitter_offset) / 1000.0)
                await asyncio.sleep(delay_s)

            server_ts = time.time() * 1000
            payload = json.dumps({
                "seq": seq_num,
                "client_ts": client_ts_val,
                "server_ts": server_ts,
                "status": "PONG"
            })
            async with send_lock:
                await websocket.send_text(payload)
        except Exception:
            pass

    try:
        while True:
            text = await websocket.receive_text()
            data = json.loads(text)
            client_ts = data.get("client_ts", 0)
            seq = int(data.get("seq", 0))

            if fault_latency_ms > 0.0 or fault_drop_rate > 0.0:
                task = asyncio.create_task(send_delayed_pong(seq, client_ts))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)
            else:
                server_ts = time.time() * 1000
                async with send_lock:
                    await websocket.send_text(json.dumps({
                        "seq": seq,
                        "client_ts": client_ts,
                        "server_ts": server_ts,
                        "status": "PONG"
                    }))
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.close()
        except Exception:
            pass
    finally:
        for t in list(pending_tasks):
            t.cancel()


@app.post("/api/v1/telemetry/report", response_model=TelemetryResponse)
async def submit_telemetry_report(report: TelemetryReportRequest):
    """Ingests and deterministically evaluates a courtroom pre-flight diagnostic report.

    Persists to SQLite, dispatches alerts if critical, and synchronizes to Airtable.
    """
    # 1. Deterministic Health Evaluation
    evaluation = evaluate_telemetry(report)

    incident_id: Optional[str] = None
    slack_sent = False
    linear_created = False

    # 2. Automated Incident Routing if Critical
    if evaluation.verdict == Verdict.CRITICAL:
        incident_id, slack_sent, linear_created, _ = await dispatch_critical_incident(report, evaluation)

    # 3. Persist Snapshot to SQLite
    snapshot_id = save_telemetry_snapshot(report, evaluation, incident_id)

    # 4. Live Airtable Synchronization
    airtable_synced = await sync_courtroom_to_airtable(report, evaluation)

    now_iso = datetime.now(timezone.utc).isoformat()

    return TelemetryResponse(
        success=True,
        snapshot_id=snapshot_id,
        courtroom_id=report.courtroom_id,
        state=report.state,
        verdict=evaluation.verdict,
        can_start_session=evaluation.can_start_session,
        evaluation=evaluation,
        incident_id=incident_id,
        airtable_synced=airtable_synced,
        slack_alert_sent=slack_sent,
        linear_ticket_created=linear_created,
        created_at=now_iso,
    )


@app.get("/api/v1/courtrooms/status", response_model=FleetStatusOverview)
async def get_fleet_courtroom_status():
    """Returns aggregated live telemetry overview across all 11 Indian partner states."""
    latest_rows = get_latest_courtrooms()

    # Calculate regional aggregates
    state_groups: Dict[str, List[Dict[str, Any]]] = {code: [] for code in STATE_NAMES.keys()}
    for row in latest_rows:
        s_code = row["state"]
        if s_code in state_groups:
            state_groups[s_code].append(row)

    regions: List[RegionalStats] = []
    verdict_counts = {"OPTIMAL": 0, "DEGRADED": 0, "CRITICAL": 0}

    incidents = get_recent_incidents(50)
    # Only active (unresolved/unclosed) incidents impact current health
    critical_incident_states = {
        inc["state"] for inc in incidents 
        if inc.get("severity") == "CRITICAL" and not (
            str(inc.get("linear_status", "")).startswith("RESOLVED") or str(inc.get("linear_status", "")).startswith("CLOSED")
        )
    }
    degraded_incident_states = {
        inc["state"] for inc in incidents 
        if inc.get("severity") == "DEGRADED" and not (
            str(inc.get("linear_status", "")).startswith("RESOLVED") or str(inc.get("linear_status", "")).startswith("CLOSED")
        )
    }

    for code, name in STATE_NAMES.items():
        courts = state_groups[code]
        opt = sum(1 for c in courts if c["verdict"] == "OPTIMAL")
        deg = sum(1 for c in courts if c["verdict"] == "DEGRADED")
        crit = sum(1 for c in courts if c["verdict"] == "CRITICAL")

        # Reconcile with active unclosed incidents so a failing state never falsely reports 100%
        if code in critical_incident_states and crit == 0:
            crit += 1
        elif code in degraded_incident_states and deg == 0 and crit == 0:
            deg += 1

        tot = len(courts)
        if tot > 0:
            health_pct = round((opt / tot * 100), 1)
        elif crit > 0:
            health_pct = 0.0
        elif deg > 0:
            health_pct = 50.0
        else:
            health_pct = 100.0

        verdict_counts["OPTIMAL"] += opt
        verdict_counts["DEGRADED"] += deg
        verdict_counts["CRITICAL"] += crit

        regions.append(RegionalStats(
            state=StateCode(code),
            state_name=name,
            total_courtrooms=tot if tot > 0 else (1 if (crit > 0 or deg > 0) else 0),
            optimal_count=opt,
            degraded_count=deg,
            critical_count=crit,
            healthy_pct=health_pct,
        ))

    total_active = len(latest_rows)
    total_monitored = max(total_active, verdict_counts["OPTIMAL"] + verdict_counts["DEGRADED"] + verdict_counts["CRITICAL"])
    fleet_health = (
        round((verdict_counts["OPTIMAL"] / total_monitored * 100), 1)
        if total_monitored > 0 else 100.0
    )

    recent_critical_count = sum(
        1 for inc in incidents 
        if inc.get("severity") == "CRITICAL" and not (
            str(inc.get("linear_status", "")).startswith("RESOLVED") or str(inc.get("linear_status", "")).startswith("CLOSED")
        )
    )

    courtroom_summaries = [
        CourtroomStatusSummary(
            courtroom_id=row["courtroom_id"],
            state=StateCode(row["state"]),
            bench_name=row["bench_name"],
            verdict=Verdict(row["verdict"]),
            latency_ms=float(row["latency_ms"]),
            packet_loss_pct=float(row["packet_loss_pct"]),
            snr_db=float(row["snr_db"]),
            can_start_session=bool(row["can_start_session"]),
            last_ping=str(row["last_ping"]),
            incident_id=row.get("incident_id"),
        )
        for row in latest_rows
    ]

    return FleetStatusOverview(
        total_active_courtrooms=total_active,
        fleet_health_pct=fleet_health,
        verdict_breakdown=verdict_counts,
        regions=regions,
        recent_critical_incidents=recent_critical_count,
        courtrooms=courtroom_summaries,
        last_updated=datetime.now(timezone.utc).isoformat(),
    )


@app.get("/api/v1/golden-profiles")
async def list_golden_profiles():
    """Returns certified Golden Standard baseline profiles for Level 4 exemplar benchmarking."""
    profiles = get_golden_profiles()
    return {"count": len(profiles), "profiles": profiles}


@app.post("/api/v1/telemetry/interview", response_model=TelemetryResponse)
async def submit_operator_interview(feedback: InterviewResponseRequest):
    """Processes technician responses to diagnostic interview questions and applies remediations."""
    report = feedback.original_report
    if not report.interview_responses:
        report.interview_responses = {}
    report.interview_responses[feedback.question_id] = feedback.selected_option

    # Re-evaluate with remediation applied
    evaluation = evaluate_telemetry(report)

    # Persist technician interaction
    save_interview_interaction(
        courtroom_id=feedback.courtroom_id,
        question_id=feedback.question_id,
        selected_option=feedback.selected_option,
        remediation_applied=feedback.remediation_applied,
        result_verdict=evaluation.verdict.value,
    )

    incident_id: Optional[str] = None
    slack_sent = False
    linear_created = False

    if evaluation.verdict == Verdict.CRITICAL:
        incident_id, slack_sent, linear_created, _ = await dispatch_critical_incident(report, evaluation)

    snapshot_id = save_telemetry_snapshot(report, evaluation, incident_id)
    airtable_synced = await sync_courtroom_to_airtable(report, evaluation)

    now_iso = datetime.now(timezone.utc).isoformat()
    return TelemetryResponse(
        success=True,
        snapshot_id=snapshot_id,
        courtroom_id=report.courtroom_id,
        state=report.state,
        verdict=evaluation.verdict,
        can_start_session=evaluation.can_start_session,
        evaluation=evaluation,
        incident_id=incident_id,
        airtable_synced=airtable_synced,
        slack_alert_sent=slack_sent,
        linear_ticket_created=linear_created,
        created_at=now_iso,
    )


@app.get("/api/v1/courtrooms/{courtroom_id}/history")
async def get_single_courtroom_history(courtroom_id: str, limit: int = 50):
    """Retrieves time-series telemetry records for a single courtroom."""
    history = get_courtroom_history(courtroom_id, limit)
    if not history:
        raise HTTPException(status_code=404, detail=f"No telemetry found for courtroom {courtroom_id}")
    return {"courtroom_id": courtroom_id.upper(), "records_count": len(history), "history": history}


@app.get("/api/v1/incidents")
async def get_incidents_feed(limit: int = 50):
    """Retrieves live incident feed with Slack and Linear dispatch receipts."""
    incidents = get_recent_incidents(limit)
    return {"count": len(incidents), "incidents": incidents}


@app.post("/api/v1/sync/airtable")
async def trigger_airtable_sync():
    """Manually triggers synchronization of all active courtrooms to Airtable partner base."""
    result = await sync_all_active_courtrooms()
    return result


@app.get("/api/v1/health")
async def health_check():
    """Health check endpoint validating runtime integrity and SQLite connectivity."""
    db_ok = False
    try:
        from src.database import get_connection
        with get_connection() as conn:
            cursor = conn.execute("SELECT 1")
            db_ok = (cursor.fetchone()[0] == 1)
    except Exception:
        db_ok = False

    return {
        "status": "HEALTHY" if db_ok else "UNHEALTHY",
        "service": "Adalat-Pulse Telemetry Gateway",
        "version": "1.0.0",
        "database_connected": db_ok,
        "environment": settings.APP_ENV,
        "slack_configured": bool(settings.SLACK_WEBHOOK_URL),
        "linear_configured": bool(settings.LINEAR_API_KEY and settings.LINEAR_TEAM_ID),
        "airtable_configured": bool(settings.AIRTABLE_API_KEY and settings.AIRTABLE_BASE_ID),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
