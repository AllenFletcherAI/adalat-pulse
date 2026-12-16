"""JSON logs and optional Sentry, both with secrets scrubbed.

Logs carry only allowlisted fields (no request bodies, headers or record extras).
Sentry starts only when SENTRY_DSN is set; it never receives PII, headers, cookies or bodies.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from src.config import settings

LOG_FIELDS = ("ts", "level", "logger", "msg", "exc")

# Defence in depth: a message should never contain these, but if one does it is masked.
_SECRET_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.I),
    re.compile(r"\badp_[A-Za-z0-9_-]{8,}"),                    # operator tokens
    re.compile(r"https://hooks\.slack\.com/[^\s\"']+"),          # Slack webhook URL
    re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{8,}"),          # Linear keys
    re.compile(r"\bpat[A-Za-z0-9]{10,}\.[A-Za-z0-9]{16,}"),      # Airtable personal access tokens
]


def redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: Dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if record.exc_info:
            entry["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps({k: entry[k] for k in LOG_FIELDS if k in entry})


def setup_logging() -> None:
    """Sends the app's own loggers ("adalat.*") to stderr as one JSON object per line."""
    logger = logging.getLogger("adalat")
    if any(isinstance(h.formatter, JsonFormatter) for h in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def scrub_event(event: Dict[str, Any], hint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Sentry before_send: keep method and path only, drop headers, cookies, body, query and user."""
    request = event.get("request") or {}
    url = str(request.get("url", "")).split("?")[0]
    event["request"] = {"method": request.get("method"), "url": url}
    event.pop("user", None)
    for exc in (event.get("exception") or {}).get("values", []) or []:
        if isinstance(exc.get("value"), str):
            exc["value"] = redact(exc["value"])
        for frame in (exc.get("stacktrace") or {}).get("frames", []) or []:
            frame.pop("vars", None)
    if isinstance(event.get("message"), str):
        event["message"] = redact(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict) and isinstance(logentry.get("message"), str):
        logentry["message"] = redact(logentry["message"])
    return event


def scrub_breadcrumb(crumb: Dict[str, Any], hint: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Outgoing HTTP breadcrumbs would carry the Slack webhook URL; drop their data."""
    if crumb.get("category") in ("httplib", "http"):
        crumb.pop("data", None)
    if isinstance(crumb.get("message"), str):
        crumb["message"] = redact(crumb["message"])
    return crumb


def init_sentry() -> bool:
    if not settings.SENTRY_DSN:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        send_default_pii=False,
        include_local_variables=False,
        traces_sample_rate=0.0,
        before_send=scrub_event,
        before_breadcrumb=scrub_breadcrumb,
    )
    return True
