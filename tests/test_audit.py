"""Phase 3, Step 9: append-only audit log of operator writes."""

import sqlite3

import pytest
from httpx import AsyncClient, ASGITransport

from src.database import get_audit_log, get_connection
from src.main import app
from tests.test_security import _payload


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_report_writes_one_audit_row_with_operator(admin_headers):
    async with _client() as client:
        res = await client.post("/api/v1/telemetry/report", json=_payload(), headers=admin_headers)
    assert res.status_code == 200
    rows = [r for r in get_audit_log() if r["action"] == "telemetry.report"]
    assert len(rows) == 1
    row = rows[0]
    assert row["courtroom_id"] == "DL-HC-CRT04" and row["state"] == "DL"
    assert row["operator_id"] is not None
    assert str(res.json()["snapshot_id"]) in row["detail_json"]


@pytest.mark.asyncio
async def test_rejected_write_leaves_no_audit_row(make_operator_headers):
    headers = make_operator_headers("RJ")
    async with _client() as client:
        res = await client.post("/api/v1/telemetry/report", json=_payload(), headers=headers)
    assert res.status_code == 403
    assert not [r for r in get_audit_log() if r["action"].startswith("telemetry.")]


@pytest.mark.asyncio
async def test_airtable_sync_is_audited_and_only_queues(admin_headers, monkeypatch):
    from src.config import settings
    monkeypatch.setattr(settings, "AIRTABLE_API_KEY", "test-key")
    monkeypatch.setattr(settings, "AIRTABLE_BASE_ID", "appTEST")
    async with _client() as client:
        await client.post("/api/v1/telemetry/report", json=_payload(), headers=admin_headers)
        res = await client.post("/api/v1/sync/airtable", headers=admin_headers)
    assert res.status_code == 200 and res.json()["queued_count"] == 1
    assert any(r["action"] == "airtable.sync_all" for r in get_audit_log())
    with get_connection() as conn:
        rows = conn.execute("SELECT kind, dedupe_key, status FROM outbox").fetchall()
    assert [tuple(r) for r in rows] == [("airtable", "airtable:DL-HC-CRT04", "PENDING")]


def test_operator_create_and_revoke_are_audited(admin_headers):
    from src.database import revoke_operator
    actions = [r["action"] for r in get_audit_log()]
    assert "operator.create" in actions
    assert revoke_operator(1)
    assert get_audit_log()[0]["action"] == "operator.revoke"


@pytest.mark.parametrize("sql", ["UPDATE audit_log SET action = 'x'", "DELETE FROM audit_log"])
def test_audit_log_is_append_only(admin_headers, sql):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with get_connection() as conn:
            conn.execute(sql)


def test_audit_never_stores_token_or_hash(admin_headers):
    token = admin_headers["Authorization"].split()[1]
    with get_connection() as conn:
        token_hash = conn.execute("SELECT token_sha256 FROM operators").fetchone()[0]
        dump = "\n".join(str(tuple(r)) for r in conn.execute("SELECT * FROM audit_log"))
    assert token not in dump and token_hash not in dump
