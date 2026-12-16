"""Phase 3, Step 10: durable outbox delivery through a fake HTTP transport."""

import json
import time

import httpx
import pytest
from httpx import AsyncClient, ASGITransport

from src import alerts, outbox
from src.config import settings
from src.database import claim_outbox_rows, enqueue_outbox_rows, finish_outbox_row, get_connection
from src.main import app
from tests.test_security import _payload

CRITICAL = {"network": {"latency_ms": 40.0, "jitter_ms": 5.0, "packet_loss_pct": 6.0, "ws_rtt_ms": 50.0}}


class FakeServices:
    """Records requests and answers like Slack, Linear and Airtable."""

    def __init__(self):
        self.calls = []
        self.slack_status = 200
        self.airtable_status = 200
        self.linear_existing = []
        self.bad_airtable_ids = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append((request.url.host, body))
        if request.url.host == "hooks.slack.test":
            return httpx.Response(self.slack_status)
        if request.url.host == "api.linear.app":
            if "FindIssue" in body["query"]:
                return httpx.Response(200, json={"data": {"issues": {"nodes": self.linear_existing}}})
            return httpx.Response(200, json={"data": {"issueCreate": {"success": True, "issue": {"id": "x", "identifier": "ADL-1"}}}})
        if request.url.host == "api.airtable.com":
            ids = {r["fields"]["Courtroom ID"] for r in body["records"]}
            if ids & self.bad_airtable_ids:
                return httpx.Response(422)
            return httpx.Response(self.airtable_status)
        return httpx.Response(404)

    def hosts(self):
        return [h for h, _ in self.calls]


@pytest.fixture
def services(monkeypatch):
    fake = FakeServices()
    monkeypatch.setattr(alerts, "transport", httpx.MockTransport(fake))
    monkeypatch.setattr(settings, "SLACK_WEBHOOK_URL", "https://hooks.slack.test/T/B/X")
    monkeypatch.setattr(settings, "LINEAR_API_KEY", "lin_test")
    monkeypatch.setattr(settings, "LINEAR_TEAM_ID", "team_test")
    monkeypatch.setattr(settings, "AIRTABLE_API_KEY", "at_test")
    monkeypatch.setattr(settings, "AIRTABLE_BASE_ID", "appTEST")
    monkeypatch.setattr(outbox, "AIRTABLE_PAUSE_S", 0)
    return fake


async def _post(headers, **extra):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/api/v1/telemetry/report", json=_payload(**extra), headers=headers)


def _rows():
    with get_connection() as conn:
        return {r["kind"]: dict(r) for r in conn.execute("SELECT * FROM outbox ORDER BY id")}


def _incident():
    with get_connection() as conn:
        return dict(conn.execute("SELECT * FROM incidents").fetchone())


@pytest.mark.asyncio
async def test_critical_report_queues_alerts_without_sending(services, admin_headers):
    res = await _post(admin_headers, **CRITICAL)
    body = res.json()
    assert res.status_code == 200 and body["verdict"] == "CRITICAL"
    assert body["alert_status"] == "QUEUED" and "slack_alert_sent" not in body
    assert services.calls == [], "the request path must not call any integration"
    rows = _rows()
    assert {k: (r["status"], r["critical"]) for k, r in rows.items()} == {
        "slack": ("PENDING", 1), "linear": ("PENDING", 1), "airtable": ("PENDING", 0)}
    assert _incident()["slack_status"] == "QUEUED"


@pytest.mark.asyncio
async def test_worker_delivers_and_updates_incident(services, admin_headers):
    await _post(admin_headers, **CRITICAL)
    assert await outbox.process_due() == 3
    assert sorted(services.hosts()) == ["api.airtable.com", "api.linear.app", "hooks.slack.test"]
    assert all(r["status"] == "DONE" for r in _rows().values())
    inc = _incident()
    assert (inc["slack_status"], inc["linear_status"], inc["linear_issue_id"]) == ("DELIVERED", "CREATED_ADL-1", "ADL-1")
    assert inc["id"] in services.calls[1][1]["variables"]["input"]["title"], "incident id is the Linear dedupe marker"
    assert await outbox.process_due() == 0, "delivered rows are never sent again"


@pytest.mark.asyncio
async def test_crashed_linear_send_is_not_duplicated(services, admin_headers):
    await _post(admin_headers, **CRITICAL)
    claim_outbox_rows()  # a worker claims the rows, then the process dies
    with get_connection() as conn:
        conn.execute("UPDATE outbox SET locked_until = ?", (time.time() - 1,))
    services.linear_existing = [{"id": "x", "identifier": "ADL-9"}]  # the lost attempt did create it

    await outbox.process_due()
    linear_queries = [b["query"] for h, b in services.calls if h == "api.linear.app"]
    assert len(linear_queries) == 1 and "FindIssue" in linear_queries[0]
    assert _incident()["linear_issue_id"] == "ADL-9"


@pytest.mark.asyncio
async def test_rejected_critical_alert_never_dies(services, admin_headers, caplog):
    services.slack_status = 404  # revoked webhook
    await _post(admin_headers, **CRITICAL)
    for _ in range(10):
        with get_connection() as conn:
            conn.execute("UPDATE outbox SET next_attempt_at = 0 WHERE kind = 'slack'")
        await outbox.process_due()
    slack = _rows()["slack"]
    assert slack["status"] == "PENDING" and slack["attempts"] == 10
    assert _incident()["slack_status"] == "RETRYING_FAILED_HTTP_404"
    assert "CRITICAL slack alert rejected" in caplog.text


@pytest.mark.asyncio
async def test_airtable_rate_limit_waits_30s(services, admin_headers):
    services.airtable_status = 429
    await _post(admin_headers)
    await outbox.process_due()
    row = _rows()["airtable"]
    assert row["status"] == "PENDING" and row["next_attempt_at"] >= time.time() + 29


def _airtable_row(courtroom_id):
    fields = {"Courtroom ID": courtroom_id, "Verdict": "OPTIMAL", "State": "DL",
              "Latency (ms)": 40.0, "Packet Loss (%)": 0.1, "ASR Ready": True}
    return {"kind": "airtable", "dedupe_key": f"airtable:{courtroom_id}", "payload": fields}


@pytest.mark.asyncio
async def test_airtable_batches_of_ten_and_isolates_bad_record(services):
    enqueue_outbox_rows([_airtable_row(f"DL-HC-C{i:02d}") for i in range(12)])
    services.bad_airtable_ids = {"DL-HC-C03"}
    await outbox.process_due()
    batch_sizes = [len(b["records"]) for h, b in services.calls if h == "api.airtable.com"]
    assert batch_sizes[0] == 10 and max(batch_sizes) == 10
    with get_connection() as conn:
        status = {r[0]: r[1] for r in conn.execute("SELECT dedupe_key, status FROM outbox")}
    assert status.pop("airtable:DL-HC-C03") == "FAILED"
    assert set(status.values()) == {"DONE"}


@pytest.mark.asyncio
async def test_repeated_reports_coalesce_to_latest(services, admin_headers):
    await _post(admin_headers)
    await _post(admin_headers, network={"latency_ms": 222.0, "jitter_ms": 5.0, "packet_loss_pct": 0.1, "ws_rtt_ms": 50.0})
    rows = _rows()
    assert len([k for k in rows if k == "airtable"]) == 1
    assert json.loads(rows["airtable"]["payload_json"])["Latency (ms)"] == 222.0


def test_newer_enqueue_voids_inflight_lease(services):
    enqueue_outbox_rows([_airtable_row("DL-HC-C01")])
    (claimed,) = claim_outbox_rows()
    enqueue_outbox_rows([_airtable_row("DL-HC-C01")])  # newer snapshot arrives mid-send
    assert finish_outbox_row(claimed, "DONE") is False
    assert _rows()["airtable"]["status"] == "PENDING"


@pytest.mark.asyncio
async def test_poison_row_does_not_stall_others(services, admin_headers):
    await _post(admin_headers, **CRITICAL)
    with get_connection() as conn:
        conn.execute("UPDATE outbox SET payload_json = 'not json' WHERE kind = 'slack'")
        conn.execute("UPDATE outbox SET attempts = 2000 WHERE kind = 'linear'")
    services.linear_existing = []
    services.slack_status = 500
    await outbox.process_due()
    rows = _rows()
    assert rows["airtable"]["status"] == "DONE" and rows["linear"]["status"] == "DONE"
    assert rows["slack"]["status"] == "PENDING" and rows["slack"]["last_error"] == "ERROR: JSONDecodeError"
    assert outbox.backoff_seconds(2000) <= outbox.BACKOFF_CAP_S + 1


@pytest.mark.asyncio
async def test_overdue_critical_alert_is_reported(services, admin_headers, caplog):
    services.slack_status = 500
    await _post(admin_headers, **CRITICAL)
    with get_connection() as conn:
        conn.execute("UPDATE outbox SET created_at = created_at - 600 WHERE critical = 1")
    assert outbox.check_stuck_critical() == 2
    assert "undelivered for over 5 minutes" in caplog.text
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        feed = (await client.get("/api/v1/incidents")).json()
    assert feed["overdue_critical_alerts"] == 2 and feed["critical_alerting_enabled"] is True


@pytest.mark.asyncio
async def test_unconfigured_alerting_is_explicit(admin_headers):
    res = await _post(admin_headers, **CRITICAL)
    assert res.json()["alert_status"] == "NOT_CONFIGURED"
    assert {r["status"] for r in _rows().values()} == {"SKIPPED"}
    assert outbox.any_integration_configured() is False, "the worker is never started in tests"
