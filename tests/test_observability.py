"""Phase 3, Step 11: JSON logs and Sentry scrubbing never leak secrets."""

import json
import logging

from src.auth import generate_token
from src.observability import JsonFormatter, LOG_FIELDS, init_sentry, redact, scrub_breadcrumb, scrub_event

TOKEN = generate_token()
WEBHOOK = "https://hooks.slack.com/services/T000/B000/abcdefghijklmnop"


def _format(msg, *args, exc_info=None, **extra):
    record = logging.LogRecord("adalat.test", logging.ERROR, __file__, 1, msg, args, exc_info)
    record.__dict__.update(extra)
    return json.loads(JsonFormatter().format(record))


def test_log_lines_are_json_with_allowlisted_fields_only():
    entry = _format("hello %s", "world", body={"secret": 1}, authorization=f"Bearer {TOKEN}")
    assert entry["msg"] == "hello world" and entry["level"] == "ERROR"
    assert set(entry) <= set(LOG_FIELDS)


def test_log_messages_and_tracebacks_are_redacted():
    try:
        raise RuntimeError(f"posting to {WEBHOOK} with {TOKEN}")
    except RuntimeError:
        import sys
        entry = _format("auth header Bearer %s failed", TOKEN, exc_info=sys.exc_info())
    dump = json.dumps(entry)
    assert TOKEN not in dump and WEBHOOK not in dump and "[REDACTED]" in entry["msg"]


def test_redact_covers_known_secret_shapes():
    for secret in (TOKEN, WEBHOOK, "lin_api_" + "a" * 30, "pat" + "A" * 14 + "." + "b" * 40):
        assert secret not in redact(f"value={secret} end")


def test_sentry_event_keeps_no_request_data():
    event = {
        "request": {
            "method": "POST",
            "url": "http://x/api/v1/telemetry/report?token=abc",
            "headers": {"Authorization": f"Bearer {TOKEN}"},
            "cookies": {"session": "s"},
            "data": {"courtroom_id": "DL-HC-CRT04"},
        },
        "user": {"ip_address": "10.0.0.1"},
        "exception": {"values": [{"value": f"bad {TOKEN}", "stacktrace": {"frames": [{"vars": {"token": TOKEN}}]}}]},
    }
    out = scrub_event(event)
    assert out["request"] == {"method": "POST", "url": "http://x/api/v1/telemetry/report"}
    assert "user" not in out
    assert TOKEN not in json.dumps(out)


def test_sentry_http_breadcrumbs_drop_urls():
    crumb = scrub_breadcrumb({"category": "httplib", "data": {"url": WEBHOOK}})
    assert "data" not in crumb


def test_sentry_off_without_dsn():
    assert init_sentry() is False
