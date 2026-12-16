"""Security regression tests (Phase 2, Steps 2-4): auth, RBAC, CORS, input bounds, headers, WS limits."""

import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient, ASGITransport
from pydantic import ValidationError

from src.main import app
from src.models import TelemetryReportRequest, InterviewResponseRequest


def _payload(courtroom_id="DL-HC-CRT04", state="DL", **extra):
    body = {
        "courtroom_id": courtroom_id,
        "state": state,
        "bench_name": "Delhi High Court Bench 04",
        "network": {"latency_ms": 40.0, "jitter_ms": 5.0, "packet_loss_pct": 0.1, "ws_rtt_ms": 50.0},
        "hardware": {"mic_sample_rate_hz": 16000, "snr_db": 25.0},
    }
    body.update(extra)
    return body


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --- Step 2: authentication and state-scoped authorization ---

@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/v1/telemetry/report", "/api/v1/sync/airtable"])
async def test_write_endpoints_require_token(path):
    async with _client() as client:
        res = await client.post(path, json=_payload())
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_invalid_token_rejected():
    async with _client() as client:
        res = await client.post("/api/v1/telemetry/report", json=_payload(),
                                headers={"Authorization": "Bearer adp_not_a_real_token"})
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_operator_cannot_write_other_state(make_operator_headers):
    headers = make_operator_headers("RJ")
    async with _client() as client:
        res = await client.post("/api/v1/telemetry/report", json=_payload(), headers=headers)
    assert res.status_code == 403


@pytest.mark.asyncio
async def test_operator_can_write_own_state(make_operator_headers):
    headers = make_operator_headers("DL,RJ")
    async with _client() as client:
        res = await client.post("/api/v1/telemetry/report", json=_payload(), headers=headers)
    assert res.status_code == 200


@pytest.mark.asyncio
async def test_airtable_bulk_sync_is_admin_only(make_operator_headers, admin_headers):
    async with _client() as client:
        denied = await client.post("/api/v1/sync/airtable", headers=make_operator_headers("DL"))
        allowed = await client.post("/api/v1/sync/airtable", headers=admin_headers)
    assert denied.status_code == 403
    assert allowed.status_code == 200


def test_revoked_token_rejected(make_operator_headers):
    from src.database import list_operators, revoke_operator
    headers = make_operator_headers("DL")
    revoke_operator(list_operators()[-1]["id"])
    with TestClient(app) as client:
        res = client.post("/api/v1/telemetry/report", json=_payload(), headers=headers)
    assert res.status_code == 401


# --- Step 2: CORS ---

@pytest.mark.asyncio
async def test_cors_does_not_reflect_foreign_origin():
    async with _client() as client:
        res = await client.options("/api/v1/telemetry/report", headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
    assert "access-control-allow-origin" not in res.headers


# --- Step 3: input cleaning and bounds ---

@pytest.mark.parametrize("bad_id", [
    "<IMG SRC=X ONERROR=&#97;>",
    "X' OR TRUE() OR '",
    "DL-HC-İCRT",
    "DL HC CRT04",
])
def test_courtroom_id_rejects_markup_quotes_and_lookalikes(bad_id):
    with pytest.raises(ValidationError):
        TelemetryReportRequest(**_payload(courtroom_id=bad_id))


def test_courtroom_id_strips_control_chars_and_uppercases():
    report = TelemetryReportRequest(**_payload(courtroom_id=" dl-hc-\u200bcrt04\x07 "))
    assert report.courtroom_id == "DL-HC-CRT04"


def test_courtroom_prefix_must_match_state():
    with pytest.raises(ValidationError):
        TelemetryReportRequest(**_payload(courtroom_id="RJ-DC-JPR02", state="DL"))


def test_interview_ids_must_match():
    with pytest.raises(ValidationError):
        InterviewResponseRequest(
            courtroom_id="DL-HC-CRT05", question_id="Q-AUDIO-FAN", selected_option="Fan Turned Off",
            original_report=_payload(),
        )


def test_interview_text_is_bounded():
    with pytest.raises(ValidationError):
        InterviewResponseRequest(
            courtroom_id="DL-HC-CRT04", question_id="Q-AUDIO-FAN", selected_option="x" * 201,
            original_report=_payload(),
        )


def test_interview_responses_dict_is_bounded():
    with pytest.raises(ValidationError):
        TelemetryReportRequest(**_payload(interview_responses={f"Q-{i}": "a" for i in range(11)}))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [-1, 0, 201])
async def test_read_limits_are_bounded(limit):
    async with _client() as client:
        res = await client.get(f"/api/v1/incidents?limit={limit}")
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_history_rejects_malformed_id():
    async with _client() as client:
        res = await client.get("/api/v1/courtrooms/%3Cscript%3E/history")
    assert res.status_code == 404


# --- Step 4: output safety, headers, compression, docs ---

@pytest.mark.asyncio
async def test_security_headers_and_gzip():
    async with _client() as client:
        res = await client.get("/", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in res.headers["content-security-policy"]
    assert res.headers.get("content-encoding") == "gzip"


@pytest.mark.asyncio
async def test_api_docs_disabled_by_default():
    async with _client() as client:
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


# --- Step 3: WebSocket probe limits ---

def test_ws_ignores_malformed_frames_and_keeps_serving():
    with TestClient(app) as client, client.websocket_connect("/ws/probe") as ws:
        ws.send_text("not json")
        ws.send_text('"just a string"')
        ws.send_text('{"seq": "abc"}')
        ws.send_text('{"seq": 7, "client_ts": 123.5}')
        pong = ws.receive_json()
    assert pong["seq"] == 7 and pong["status"] == "PONG"


def test_ws_closes_on_oversized_frame():
    from starlette.websockets import WebSocketDisconnect
    with TestClient(app) as client, client.websocket_connect("/ws/probe") as ws:
        ws.send_text("x" * 5000)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
    assert exc.value.code == 1009


def test_ws_rejects_foreign_origin():
    from starlette.websockets import WebSocketDisconnect
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/probe", headers={"Origin": "https://evil.example"}) as ws:
                ws.receive_text()


def test_ws_connection_cap_enforced(monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    from src.config import settings
    monkeypatch.setattr(settings, "WS_MAX_CONNECTIONS", 1)
    with TestClient(app) as client, client.websocket_connect("/ws/probe") as first:
        first.send_text('{"seq": 1, "client_ts": 1}')
        assert first.receive_json()["seq"] == 1
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/probe") as second:
                second.receive_text()
    # The slot is released after the first socket closes.
    with TestClient(app) as client, client.websocket_connect("/ws/probe") as again:
        again.send_text('{"seq": 2, "client_ts": 1}')
        assert again.receive_json()["seq"] == 2


def test_ws_probe_never_simulates_faults_for_a_critical_bench():
    # A stored CRITICAL verdict must not make the probe delay or drop packets: it only measures.
    # shortcut: a regression that drops packets hangs this test instead of failing it; add pytest-timeout if CI needs a hard stop.
    import time
    from src.database import save_telemetry_snapshot
    from src.evaluator import evaluate_telemetry

    bad = _payload()
    bad["network"].update(packet_loss_pct=9.0, latency_ms=400.0)
    report = TelemetryReportRequest(**bad)
    evaluation = evaluate_telemetry(report)
    assert evaluation.verdict.value == "CRITICAL"
    with TestClient(app) as client:
        save_telemetry_snapshot(report, evaluation)
        with client.websocket_connect("/ws/probe?courtroom_id=DL-HC-CRT04") as ws:
            start = time.monotonic()
            for seq in range(1, 21):
                ws.send_text(f'{{"seq": {seq}, "client_ts": 1}}')
            seqs = [ws.receive_json()["seq"] for _ in range(20)]
            elapsed = time.monotonic() - start
    assert seqs == list(range(1, 21))
    assert elapsed < 1.0
