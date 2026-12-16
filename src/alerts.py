"""Incident building and delivery for Slack and Linear.

Delivery runs in the outbox worker (src/outbox.py), never on the request path.
Each sender returns a SendResult; the worker decides retry, done or failed.
"""

import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx

from src.config import settings
from src.models import EvaluationResult, TelemetryReportRequest

HTTP_TIMEOUT_S = 8.0
# Tests set this to an httpx.MockTransport; production uses the real network.
transport: Optional[httpx.AsyncBaseTransport] = None


@dataclass
class SendResult:
    ok: bool
    status_code: Optional[int] = None
    external_id: Optional[str] = None
    retry_after: Optional[float] = None
    error: Optional[str] = None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, transport=transport)


def build_critical_incident(report: TelemetryReportRequest, evaluation: EvaluationResult) -> Dict[str, Any]:
    """Builds the incident row plus the Slack and Linear payloads for one CRITICAL report."""
    ts_compact = datetime.now(timezone.utc).strftime("%y%m%d-%H%M%S")
    # Random suffix: two CRITICAL reports in the same second must not collide on the primary key.
    incident_id = f"INC-{report.state.value}-{report.courtroom_id}-{ts_compact}-{secrets.token_hex(2)}"

    # The incident id in the title is the Linear dedupe marker (searched before any retry).
    title = f"[Courtroom P0 Alert] {report.courtroom_id} ({report.state.value}) - Pre-Flight Diagnostic Failed - {incident_id}"
    reasons_text = "\n• " + "\n• ".join(evaluation.reason_codes)

    details = (
        f"**Courtroom ID:** {report.courtroom_id}\n"
        f"**State / Bench:** {report.state.value} | {report.bench_name}\n"
        f"**Verdict:** {evaluation.verdict.value}\n"
        f"**Can Start Session:** {evaluation.can_start_session}\n\n"
        f"### Breached Quality Gates:\n{reasons_text}\n\n"
        f"### Telemetry Snapshot:\n"
        f"- Packet Loss: `{report.network.packet_loss_pct:.1f}%`\n"
        f"- Latency: `{report.network.latency_ms:.0f} ms`\n"
        f"- Jitter: `{report.network.jitter_ms:.1f} ms`\n"
        f"- WS RTT: `{report.network.ws_rtt_ms:.0f} ms`\n"
        f"- Mic Sample Rate: `{report.hardware.mic_sample_rate_hz} Hz`\n"
        f"- Audio SNR: `{report.hardware.snr_db:.1f} dB`\n"
        f"- Input Device: `{report.hardware.mic_device_name}`\n"
    )

    slack_payload = {
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"[CRITICAL TELEMETRY] {report.courtroom_id}"
                }
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Courtroom:*\n`{report.courtroom_id}` ({report.state.value})"},
                    {"type": "mrkdwn", "text": f"*Bench:*\n{report.bench_name}"},
                    {"type": "mrkdwn", "text": f"*Packet Loss:*\n`{report.network.packet_loss_pct:.1f}%` (Limit: 2.0%)"},
                    {"type": "mrkdwn", "text": f"*Latency:*\n`{report.network.latency_ms:.0f} ms` (Limit: 300 ms)"},
                    {"type": "mrkdwn", "text": f"*Audio SNR:*\n`{report.hardware.snr_db:.1f} dB` (Min: 12.0 dB)"},
                    {"type": "mrkdwn", "text": f"*Sample Rate:*\n`{report.hardware.mic_sample_rate_hz} Hz` (Min: 16k)"}
                ]
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Root Cause:*\n{reasons_text}\n\n*Action Required:* Switch courtroom terminal to secondary 4G backup dongle or check audio interface."
                }
            },
            {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"Incident ID: `{incident_id}` | Adalat-Pulse Telemetry Gateway"}
                ]
            }
        ]
    }

    return {
        "incident_id": incident_id,
        "title": title,
        "details": details,
        "slack_payload": slack_payload,
        "linear_input": {"title": title, "description": details, "priority": 1},  # 1 = Urgent (P0)
    }


def slack_configured() -> bool:
    return bool(settings.SLACK_WEBHOOK_URL)


def linear_configured() -> bool:
    return bool(settings.LINEAR_API_KEY and settings.LINEAR_TEAM_ID)


async def send_slack(payload: Dict[str, Any]) -> SendResult:
    try:
        async with _client() as client:
            res = await client.post(settings.SLACK_WEBHOOK_URL, json=payload)
        if res.status_code == 200:
            return SendResult(ok=True, status_code=200)
        return SendResult(ok=False, status_code=res.status_code, retry_after=_retry_after(res),
                          error=f"FAILED_HTTP_{res.status_code}")
    except httpx.HTTPError as e:
        return SendResult(ok=False, error=f"ERROR: {type(e).__name__}")


LINEAR_URL = "https://api.linear.app/graphql"
CREATE_ISSUE = """
mutation CreateIssue($input: IssueCreateInput!) {
    issueCreate(input: $input) { success issue { id identifier } }
}
"""
FIND_ISSUE = """
query FindIssue($marker: String!) {
    issues(filter: { title: { contains: $marker } }, first: 1) { nodes { id identifier } }
}
"""


async def _linear(query: str, variables: Dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": settings.LINEAR_API_KEY, "Content-Type": "application/json"}
    async with _client() as client:
        return await client.post(LINEAR_URL, json={"query": query, "variables": variables}, headers=headers)


async def send_linear(linear_input: Dict[str, Any], marker: str, check_existing: bool) -> SendResult:
    """Creates the Linear issue. On a retry, first looks for an issue that an earlier
    attempt created (marker in the title), so a lost response does not duplicate it.
    The search index can lag, so this dedupe is best-effort."""
    try:
        if check_existing:
            res = await _linear(FIND_ISSUE, {"marker": marker})
            if res.status_code == 200:
                nodes = (res.json().get("data") or {}).get("issues", {}).get("nodes") or []
                if nodes:
                    return SendResult(ok=True, status_code=200, external_id=nodes[0].get("identifier") or nodes[0].get("id"))
        res = await _linear(CREATE_ISSUE, {"input": {"teamId": settings.LINEAR_TEAM_ID, **linear_input}})
        if res.status_code != 200:
            return SendResult(ok=False, status_code=res.status_code, retry_after=_retry_after(res),
                              error=f"FAILED_HTTP_{res.status_code}")
        issue_data = (res.json().get("data") or {}).get("issueCreate") or {}
        if issue_data.get("success"):
            issue = issue_data.get("issue") or {}
            return SendResult(ok=True, status_code=200, external_id=issue.get("identifier") or issue.get("id"))
        return SendResult(ok=False, status_code=200, error="FAILED: issueCreate returned success=false")
    except (httpx.HTTPError, ValueError) as e:
        return SendResult(ok=False, error=f"ERROR: {type(e).__name__}")


def _retry_after(res: httpx.Response) -> Optional[float]:
    try:
        return float(res.headers["Retry-After"])
    except (KeyError, ValueError):
        return None
