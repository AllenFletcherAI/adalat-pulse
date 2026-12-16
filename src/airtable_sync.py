"""Airtable partner base delivery: batched upserts keyed on the Courtroom ID field.

Delivery runs in the outbox worker (src/outbox.py). Airtable limits a base to
5 requests per second and 10 records per request; on a 429 it asks for a 30 s wait.
Upsert needs "Courtroom ID" to be a plain text field that uniquely identifies a row.
"""

import urllib.parse
from typing import Any, Dict, List

import httpx

from src import alerts
from src.alerts import SendResult
from src.config import settings

AIRTABLE_BATCH_SIZE = 10
AIRTABLE_RATE_LIMIT_WAIT_S = 30.0


def airtable_configured() -> bool:
    return bool(settings.AIRTABLE_API_KEY and settings.AIRTABLE_BASE_ID)


def get_table_url() -> str:
    """Constructs Airtable REST API endpoint for the configured base and table."""
    if not settings.AIRTABLE_BASE_ID:
        raise ValueError("AIRTABLE_BASE_ID is not configured.")
    encoded_table = urllib.parse.quote(settings.AIRTABLE_TABLE_NAME)
    return f"https://api.airtable.com/v0/{settings.AIRTABLE_BASE_ID}/{encoded_table}"


def airtable_fields(courtroom_id: str, state: str, verdict: str, latency_ms: float,
                    packet_loss_pct: float, can_start_session: bool) -> Dict[str, Any]:
    return {
        "Courtroom ID": courtroom_id,
        "Verdict": verdict,
        "State": state,
        "Latency (ms)": round(latency_ms, 1),
        "Packet Loss (%)": round(packet_loss_pct, 1),
        "ASR Ready": bool(can_start_session),
    }


async def send_airtable_batch(fields_list: List[Dict[str, Any]]) -> SendResult:
    """Upserts up to 10 courtroom rows in one PATCH request."""
    body = {
        "performUpsert": {"fieldsToMergeOn": ["Courtroom ID"]},
        "records": [{"fields": f} for f in fields_list],
        "typecast": True,
    }
    headers = {"Authorization": f"Bearer {settings.AIRTABLE_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=alerts.HTTP_TIMEOUT_S, transport=alerts.transport) as client:
            res = await client.patch(get_table_url(), json=body, headers=headers)
        if res.status_code == 200:
            return SendResult(ok=True, status_code=200)
        retry_after = AIRTABLE_RATE_LIMIT_WAIT_S if res.status_code == 429 else None
        return SendResult(ok=False, status_code=res.status_code, retry_after=retry_after,
                          error=f"FAILED_HTTP_{res.status_code}")
    except httpx.HTTPError as e:
        return SendResult(ok=False, error=f"ERROR: {type(e).__name__}")
