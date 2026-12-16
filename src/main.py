"""FastAPI REST Gateway & Real-Time WebSocket Probe for Adalat-Pulse."""

import os
import json
import logging
import time
import asyncio
import random
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from typing import List, Dict, Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from src.config import settings
from src.observability import init_sentry, setup_logging
from src.auth import Operator, require_admin, require_operator, require_state_access
from src.models import (
    normalize_courtroom_id,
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
    record_audit,
    enqueue_outbox_rows,
    count_overdue_critical_outbox,
    get_courtroom_interviews,
)
from src.evaluator import evaluate_telemetry
from src.alerts import build_critical_incident, linear_configured, slack_configured
from src.airtable_sync import airtable_configured, airtable_fields
from src import outbox


setup_logging()
init_sentry()
logger = logging.getLogger("adalat.api")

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
    """Initializes the database and starts the outbox worker when an integration is set."""
    init_db()
    if not (slack_configured() or linear_configured()):
        logger.error("CRITICAL alerting is disabled: no Slack webhook or Linear key is configured.")
    worker: Optional[asyncio.Task] = None
    if settings.OUTBOX_WORKER_ENABLED and outbox.any_integration_configured():
        worker = asyncio.create_task(outbox.run_worker())
    try:
        yield
    finally:
        if worker:
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Adalat-Pulse Telemetry Gateway",
    description="Edge-ready Courtroom Pre-Flight Diagnostic & Deployment Telemetry Gateway for Adalat AI",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.API_DOCS_ENABLED else None,
    redoc_url="/redoc" if settings.API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if settings.API_DOCS_ENABLED else None,
)

# CORS: same origin only by default. Extra origins come from ALLOWED_ORIGINS in .env.
ALLOWED_ORIGINS: List[str] = [o.strip().rstrip("/") for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
if ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key"],
    )

app.add_middleware(GZipMiddleware, minimum_size=1024)

# shortcut: 'unsafe-inline' is required by the Tailwind Play CDN (inline config + injected styles);
# drop it once Tailwind is precompiled.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com",
    "style-src 'self' 'unsafe-inline' https://api.fontshare.com https://fonts.googleapis.com",
    "font-src 'self' https://cdn.fontshare.com https://fonts.gstatic.com",
    "img-src 'self' data:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
}


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    for header, value in SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    return response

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


WS_MAX_PENDING_PONGS = 100
_active_ws_connections = 0


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    """Browsers do not apply CORS to WebSockets, so check Origin here. Non-browser probes send none."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    return urlsplit(origin).netloc == websocket.headers.get("host", "") or origin.rstrip("/") in ALLOWED_ORIGINS


@app.websocket("/ws/probe")
async def websocket_telemetry_probe(websocket: WebSocket):
    """Real-time WebSocket ping/pong probe to measure actual courtroom network latency and jitter.

    Accepts optional courtroom_id query param so active persistent router faults in SQLite
    manifest at the real transport layer (delayed async echo and dropped packets) without
    client-side hardcoded overrides.
    """
    global _active_ws_connections
    if not _ws_origin_allowed(websocket) or _active_ws_connections >= settings.WS_MAX_CONNECTIONS:
        await websocket.close(code=1008)
        return
    # Reserve the slot before any await so concurrent connects cannot overshoot the cap.
    _active_ws_connections += 1
    try:
        await websocket.accept()
        await _serve_probe(websocket)
    finally:
        _active_ws_connections -= 1


async def _serve_probe(websocket: WebSocket) -> None:
    """Runs the ping/pong loop for one accepted probe connection."""
    try:
        courtroom_id = normalize_courtroom_id(websocket.query_params.get("courtroom_id") or "")
    except ValueError:
        courtroom_id = ""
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

    window_start = time.monotonic()
    window_count = 0
    try:
        while True:
            text = await websocket.receive_text()
            if len(text) > settings.WS_MAX_MESSAGE_BYTES:
                await websocket.close(code=1009)
                break

            now = time.monotonic()
            if now - window_start >= 1.0:
                window_start, window_count = now, 0
            window_count += 1
            if window_count > settings.WS_MAX_MESSAGES_PER_SEC:
                continue  # flood: drop excess pings; the client sees them as lost packets

            try:
                data = json.loads(text)
                seq = int(data.get("seq", 0))
                client_ts = data.get("client_ts", 0)
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue  # malformed frame: ignore instead of closing the probe
            if not isinstance(client_ts, (int, float)) or isinstance(client_ts, bool):
                client_ts = 0

            if fault_latency_ms > 0.0 or fault_drop_rate > 0.0:
                if len(pending_tasks) >= WS_MAX_PENDING_PONGS:
                    continue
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
async def submit_telemetry_report(report: TelemetryReportRequest, operator: Operator = Depends(require_operator)):
    """Ingests and deterministically evaluates a courtroom pre-flight diagnostic report.

    Persists to SQLite, dispatches alerts if critical, and synchronizes to Airtable.
    """
    require_state_access(operator, report.state.value)
    evaluation = evaluate_telemetry(report)
    return _persist_report(report, evaluation, operator, "telemetry.report")


def _persist_report(
    report: TelemetryReportRequest, evaluation: EvaluationResult, operator: Operator, action: str
) -> TelemetryResponse:
    """Saves the snapshot, incident, audit row and delivery rows in one transaction.

    Slack, Linear and Airtable are sent later by the outbox worker (src/outbox.py).
    """
    incident: Optional[Dict[str, Any]] = None
    outbox_rows: List[Dict[str, Any]] = []
    alert_status: Optional[str] = None

    if evaluation.verdict == Verdict.CRITICAL:
        built = build_critical_incident(report, evaluation)
        incident_id = built["incident_id"]
        slack_ok, linear_ok = slack_configured(), linear_configured()
        incident = {
            "incident_id": incident_id,
            "courtroom_id": report.courtroom_id,
            "state": report.state.value,
            "severity": "CRITICAL",
            "verdict": evaluation.verdict.value,
            "title": built["title"],
            "details": built["details"],
            "slack_status": "QUEUED" if slack_ok else "SKIPPED_NO_URL",
            "linear_status": "QUEUED" if linear_ok else "SKIPPED_NO_KEY",
        }
        outbox_rows += [
            {"kind": "slack", "dedupe_key": f"{incident_id}:slack", "payload": built["slack_payload"],
             "critical": True, "incident_id": incident_id, "status": "PENDING" if slack_ok else "SKIPPED"},
            {"kind": "linear", "dedupe_key": f"{incident_id}:linear",
             "payload": {"linear_input": built["linear_input"], "marker": incident_id},
             "critical": True, "incident_id": incident_id, "status": "PENDING" if linear_ok else "SKIPPED"},
        ]
        alert_status = "QUEUED" if (slack_ok or linear_ok) else "NOT_CONFIGURED"

    airtable_queued = airtable_configured()
    if airtable_queued:
        outbox_rows.append({
            "kind": "airtable",
            "dedupe_key": f"airtable:{report.courtroom_id}",
            "payload": airtable_fields(report.courtroom_id, report.state.value, evaluation.verdict.value,
                                       report.network.latency_ms, report.network.packet_loss_pct,
                                       evaluation.can_start_session),
        })

    incident_id = incident["incident_id"] if incident else None
    snapshot_id = save_telemetry_snapshot(
        report, evaluation, incident_id, operator_id=operator.id, action=action,
        incident=incident, outbox_rows=outbox_rows,
    )
    return TelemetryResponse(
        success=True,
        snapshot_id=snapshot_id,
        courtroom_id=report.courtroom_id,
        state=report.state,
        verdict=evaluation.verdict,
        can_start_session=evaluation.can_start_session,
        evaluation=evaluation,
        incident_id=incident_id,
        alert_status=alert_status,
        airtable_queued=airtable_queued,
        created_at=datetime.now(timezone.utc).isoformat(),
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
async def submit_operator_interview(feedback: InterviewResponseRequest, operator: Operator = Depends(require_operator)):
    """Processes technician responses to diagnostic interview questions and applies remediations."""
    require_state_access(operator, feedback.original_report.state.value)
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

    return _persist_report(report, evaluation, operator, "telemetry.interview")


@app.get("/api/v1/courtrooms/{courtroom_id}/history")
async def get_single_courtroom_history(courtroom_id: str, limit: int = Query(50, ge=1, le=200)):
    """Retrieves time-series telemetry records for a single courtroom."""
    try:
        courtroom_id = normalize_courtroom_id(courtroom_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="No telemetry found for this courtroom.")
    history = get_courtroom_history(courtroom_id, limit)
    if not history:
        raise HTTPException(status_code=404, detail=f"No telemetry found for courtroom {courtroom_id}")
    return {"courtroom_id": courtroom_id.upper(), "records_count": len(history), "history": history}


@app.get("/api/v1/incidents")
async def get_incidents_feed(limit: int = Query(50, ge=1, le=200)):
    """Retrieves live incident feed with Slack and Linear dispatch receipts."""
    incidents = get_recent_incidents(limit)
    return {
        "count": len(incidents),
        "incidents": incidents,
        "critical_alerting_enabled": slack_configured() or linear_configured(),
        "overdue_critical_alerts": count_overdue_critical_outbox(outbox.STUCK_AFTER_S),
    }


@app.post("/api/v1/sync/airtable")
async def trigger_airtable_sync(operator: Operator = Depends(require_operator)):
    """Manually triggers synchronization of all active courtrooms to Airtable partner base."""
    require_admin(operator)
    if not airtable_configured():
        return {"success": False, "queued_count": 0, "message": "Airtable credentials not configured"}
    rows = [
        {"kind": "airtable", "dedupe_key": f"airtable:{cr['courtroom_id']}",
         "payload": airtable_fields(cr["courtroom_id"], cr["state"], cr["verdict"], cr["latency_ms"],
                                    cr["packet_loss_pct"], bool(cr["can_start_session"]))}
        for cr in get_latest_courtrooms()
    ]
    record_audit(operator.id, "airtable.sync_all", {"queued": len(rows)})
    queued = enqueue_outbox_rows(rows)
    return {"success": True, "queued_count": queued, "message": f"Queued {queued} courtroom records for Airtable."}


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
