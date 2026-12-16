"""Outbox worker: delivers Slack, Linear and Airtable rows at least once.

Design (docs/council/council-transcript-2026-12-16.md):
- Rows are written in the same transaction as the report, so a crash cannot lose an alert.
- The worker leases rows before each HTTP call; an expired lease is reclaimed after a crash.
- CRITICAL rows (Slack, Linear) never give up: they retry with capped backoff and raise a
  stuck-alert error log after 5 minutes. Other rows fail after 8 attempts or on a 4xx.
- Single uvicorn process only. Two live workers could both send a row.
"""

import asyncio
import json
import logging
import random
import time
from typing import Any, Dict, List

from src import alerts
from src.airtable_sync import AIRTABLE_BATCH_SIZE, airtable_configured, send_airtable_batch
from src.alerts import SendResult
from src.database import claim_outbox_rows, count_overdue_critical_outbox, finish_outbox_row

log = logging.getLogger("adalat.outbox")

TICK_S = 1.0
ERROR_PAUSE_S = 5.0
MAX_ATTEMPTS_NON_CRITICAL = 8
BACKOFF_CAP_S = 900.0
AIRTABLE_PAUSE_S = 0.25  # 4 requests/s, under Airtable's 5 requests/s per base
STUCK_CHECK_EVERY_S = 60.0
STUCK_AFTER_S = 300.0

_CONFIGURED = {
    "slack": alerts.slack_configured,
    "linear": alerts.linear_configured,
    "airtable": airtable_configured,
}
_INCIDENT_FIELD = {"slack": "slack_status", "linear": "linear_status"}


def backoff_seconds(attempts: int) -> float:
    # Exponent clamp: a CRITICAL row retries forever, and 2 ** 1024 overflows a float.
    return min(5.0 * 2 ** min(attempts, 10), BACKOFF_CAP_S) + random.uniform(0.0, 1.0)


def _transient(res: SendResult) -> bool:
    return res.status_code is None or res.status_code == 429 or res.status_code >= 500


def _record(row: Dict[str, Any], res: SendResult) -> None:
    """Turns one send result into DONE, PENDING (retry) or FAILED."""
    field = _INCIDENT_FIELD.get(row["kind"])
    if res.ok:
        value = "DELIVERED" if row["kind"] == "slack" else f"CREATED_{res.external_id}"
        finish_outbox_row(row, "DONE", external_id=res.external_id, incident_field=field, incident_value=value)
        return

    attempts = row["attempts"] + 1
    if row["critical"] or (_transient(res) and attempts < MAX_ATTEMPTS_NON_CRITICAL):
        if row["critical"] and not _transient(res):
            # A revoked webhook or bad key: retrying will not fix it, but a CRITICAL alert never dies silently.
            log.error("CRITICAL %s alert rejected (%s); retrying. Check the integration settings.", row["kind"], res.error)
        delay = res.retry_after or backoff_seconds(row["attempts"])
        finish_outbox_row(row, "PENDING", next_attempt_at=time.time() + delay, last_error=res.error,
                          incident_field=field, incident_value=f"RETRYING_{res.error}")
    else:
        log.warning("%s delivery failed permanently for %s: %s", row["kind"], row["dedupe_key"], res.error)
        finish_outbox_row(row, "FAILED", last_error=res.error, incident_field=field, incident_value=res.error)


async def process_due() -> int:
    """Claims and delivers every due row once. Returns how many rows were claimed."""
    rows = claim_outbox_rows()
    airtable_rows: List[Dict[str, Any]] = []
    for row in rows:
        try:
            if not _CONFIGURED[row["kind"]]():
                finish_outbox_row(row, "SKIPPED", last_error="NOT_CONFIGURED")
            elif row["kind"] == "airtable":
                json.loads(row["payload_json"])  # reject a corrupt row here, not inside a batch
                airtable_rows.append(row)
            else:
                await _send_one(row)
        except Exception as e:
            _park(row, e)

    for i in range(0, len(airtable_rows), AIRTABLE_BATCH_SIZE):
        chunk = airtable_rows[i:i + AIRTABLE_BATCH_SIZE]
        try:
            await _send_airtable_chunk(chunk)
        except Exception as e:
            for row in chunk:
                _park(row, e)
    return len(rows)


async def _send_one(row: Dict[str, Any]) -> None:
    payload = json.loads(row["payload_json"])
    if row["kind"] == "slack":
        _record(row, await alerts.send_slack(payload))
    else:
        check_existing = row["attempts"] > 0 or row["was_in_flight"]
        _record(row, await alerts.send_linear(payload["linear_input"], payload["marker"], check_existing))


def _park(row: Dict[str, Any], error: Exception) -> None:
    """An unexpected error on one row reschedules that row only; the rest of the tick goes on."""
    log.exception("Outbox row %s (%s) raised; rescheduled.", row["id"], row["kind"])
    finish_outbox_row(row, "PENDING", next_attempt_at=time.time() + backoff_seconds(row["attempts"]),
                      last_error=f"ERROR: {type(error).__name__}")


async def _send_airtable_chunk(chunk: List[Dict[str, Any]]) -> None:
    res = await send_airtable_batch([json.loads(r["payload_json"]) for r in chunk])
    await asyncio.sleep(AIRTABLE_PAUSE_S)
    if not res.ok and not _transient(res) and len(chunk) > 1:
        # Airtable rejects the whole batch for one bad record: retry each row alone.
        for row in chunk:
            await _send_airtable_chunk([row])
        return
    for row in chunk:
        _record(row, res)


def check_stuck_critical() -> int:
    overdue = count_overdue_critical_outbox(STUCK_AFTER_S)
    if overdue:
        log.error("%d CRITICAL alert(s) undelivered for over %d minutes.", overdue, int(STUCK_AFTER_S // 60))
    return overdue


async def run_worker() -> None:
    """Supervisor loop: one failed tick is logged and retried, never fatal."""
    last_stuck_check = 0.0
    while True:
        try:
            claimed = await process_due()
            if time.time() - last_stuck_check >= STUCK_CHECK_EVERY_S:
                last_stuck_check = time.time()
                check_stuck_critical()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Outbox worker tick failed.")
            await asyncio.sleep(ERROR_PAUSE_S)
            continue
        await asyncio.sleep(0 if claimed else TICK_S)


def any_integration_configured() -> bool:
    return any(check() for check in _CONFIGURED.values())
