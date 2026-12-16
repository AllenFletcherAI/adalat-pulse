"""Unit tests for deterministic health evaluation and SQLite persistence."""

import pytest
from src.evaluator import evaluate_telemetry
from src.models import (
    TelemetryReportRequest,
    NetworkMetrics,
    HardwareMetrics,
    Verdict,
    StateCode,
)
from src.database import (
    save_telemetry_snapshot,
    get_latest_courtrooms,
    get_courtroom_history,
)


def test_evaluator_optimal_verdict(optimal_report: TelemetryReportRequest):
    """Verifies that optimal metrics produce an OPTIMAL verdict allowing session start."""
    result = evaluate_telemetry(optimal_report)
    assert result.verdict == Verdict.OPTIMAL
    assert result.can_start_session is True
    assert any("ALL_SYSTEMS_OPTIMAL" in code for code in result.reason_codes)


def test_evaluator_degraded_verdict(degraded_report: TelemetryReportRequest):
    """Verifies that sub-optimal metrics produce a DEGRADED verdict with warning codes."""
    result = evaluate_telemetry(degraded_report)
    assert result.verdict == Verdict.DEGRADED
    assert result.can_start_session is True
    assert any("ELEVATED_PACKET_LOSS" in code for code in result.reason_codes)
    assert any("ELEVATED_LATENCY" in code for code in result.reason_codes)
    assert any("NON_STANDARD_SAMPLE_RATE" in code for code in result.reason_codes)


def test_evaluator_critical_packet_loss(critical_packet_loss_report: TelemetryReportRequest):
    """Verifies that packet loss > 2.0% halts the session with a CRITICAL verdict."""
    result = evaluate_telemetry(critical_packet_loss_report)
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False
    assert any("HIGH_PACKET_LOSS" in code for code in result.reason_codes)


def test_evaluator_critical_audio_and_snr(critical_audio_report: TelemetryReportRequest):
    """Verifies that low sample rate and excessive room noise trigger CRITICAL."""
    result = evaluate_telemetry(critical_audio_report)
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False
    assert any("INSUFFICIENT_SAMPLE_RATE" in code for code in result.reason_codes)
    assert any("EXCESSIVE_AMBIENT_NOISE" in code for code in result.reason_codes)


def test_evaluator_critical_precedence_over_optimal():
    """Verifies that even if 5 metrics are optimal, a single critical latency breaches the gate."""
    mixed_report = TelemetryReportRequest(
        courtroom_id="DL-HC-CRT09",
        state=StateCode.DL,
        bench_name="Delhi High Court Bench 09",
        network=NetworkMetrics(
            latency_ms=450.0,  # CRITICAL (> 300 ms)
            jitter_ms=2.0,     # Optimal
            packet_loss_pct=0.0,  # Optimal
            ws_rtt_ms=40.0     # Optimal
        ),
        hardware=HardwareMetrics(
            mic_sample_rate_hz=48000,  # Optimal
            snr_db=32.0,  # Optimal
            mic_device_name="Broadcast Mic"
        )
    )
    result = evaluate_telemetry(mixed_report)
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False
    assert any("HIGH_LATENCY" in code for code in result.reason_codes)


def test_database_persistence_and_retrieval(optimal_report: TelemetryReportRequest):
    """Verifies that telemetry snapshots are persisted and queryable from SQLite."""
    eval_result = evaluate_telemetry(optimal_report)
    snapshot_id = save_telemetry_snapshot(optimal_report, eval_result)
    assert snapshot_id > 0

    latest = get_latest_courtrooms()
    assert len(latest) >= 1
    courtroom = next(c for c in latest if c["courtroom_id"] == "KL-HC-CRT01")
    assert courtroom["verdict"] == "OPTIMAL"
    assert courtroom["state"] == "KL"
    assert courtroom["can_start_session"] == 1

    history = get_courtroom_history("KL-HC-CRT01")
    assert len(history) >= 1
    assert history[0]["courtroom_id"] == "KL-HC-CRT01"


def test_evaluator_low_speech_clarity_triggers_degraded(optimal_report: TelemetryReportRequest):
    """Verifies audio clarity below 65% flags LOW_SPEECH_CLARITY and drops alignment below 100%."""
    low_clarity_report = optimal_report.model_copy(deep=True)
    low_clarity_report.hardware.audio_clarity_pct = 58.0
    low_clarity_report.hardware.audio_source_id = "kl_hc_crt01_p1"

    result = evaluate_telemetry(low_clarity_report)
    assert result.verdict == Verdict.DEGRADED
    assert result.can_start_session is True
    assert any("LOW_SPEECH_CLARITY" in code for code in result.reason_codes)
    assert result.golden_alignment is not None
    assert result.golden_alignment.alignment_pct < 100.0
    assert result.golden_alignment.gate_scores["snr"] < 100.0
    assert result.golden_alignment.summary.startswith("EXEMPLARY:") or "match" in result.golden_alignment.summary


def test_evaluator_relative_gate_scores_isolate_wan_vs_clear_audio():
    """Verifies clean audio passes its gate independently even when WAN packet loss/latency is critical."""
    report = TelemetryReportRequest(
        courtroom_id="RJ-DC-JPR02",
        state=StateCode.RJ,
        bench_name="Jaipur District Court Room 02",
        network=NetworkMetrics(
            latency_ms=340.0,      # CRITICAL (> 300 ms)
            jitter_ms=48.0,        # CRITICAL (> 40 ms)
            packet_loss_pct=3.2,   # CRITICAL (> 2.0%)
            ws_rtt_ms=380.0,
        ),
        hardware=HardwareMetrics(
            mic_sample_rate_hz=48000,
            snr_db=28.5,
            audio_clarity_pct=91.0,
            audio_source_id="rj_dc_jpr02_p1",
            mic_device_name="Courtroom Array Mic",
        ),
    )

    result = evaluate_telemetry(report)
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False
    assert result.golden_alignment is not None
    gates = result.golden_alignment.gate_scores
    assert gates["snr"] >= 90.0
    assert gates["latency"] < 40.0
    assert gates["loss"] < 40.0
    assert gates["jitter"] < 40.0
    assert 0.0 < result.golden_alignment.alignment_pct < 55.0


# --- Hard Rule #1 regression tests (Phase 2, Step 1) ---

def _report(snr_db=25.0, loss=0.1, responses=None, **net_overrides):
    net = dict(latency_ms=40.0, jitter_ms=5.0, packet_loss_pct=loss, ws_rtt_ms=50.0)
    net.update(net_overrides)
    return TelemetryReportRequest(
        courtroom_id="DL-HC-CRT04",
        state=StateCode.DL,
        bench_name="Delhi High Court Bench 04",
        network=NetworkMetrics(**net),
        hardware=HardwareMetrics(mic_sample_rate_hz=16000, snr_db=snr_db),
        interview_responses=responses,
    )


@pytest.mark.parametrize("field,value", [
    ("snr_db", float("nan")),
    ("snr_db", float("inf")),
    ("snr_db", float("-inf")),
    ("jitter_ms", float("inf")),
    ("latency_ms", float("nan")),
    ("ws_rtt_ms", float("inf")),
])
def test_non_finite_metrics_are_rejected(field, value):
    """NaN/Inf fail every gate comparison, so they must never reach the evaluator."""
    with pytest.raises(ValueError):
        if field == "snr_db":
            _report(snr_db=value)
        else:
            _report(**{field: value})


def test_fan_claim_cannot_clear_critical_snr():
    """A typed remediation answer must not lift a measured CRITICAL SNR (8 dB < 12 dB)."""
    result = evaluate_telemetry(_report(snr_db=8.0, responses={"Q-AUDIO-FAN": "Fan Turned Off"}))
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False
    assert any("REMEDIATION_NOT_APPLIED" in code for code in result.reason_codes)


def test_uplink_claim_cannot_clear_critical_loss():
    """A typed 4G switch answer must not lift a measured CRITICAL packet loss (2.7% > 2.0%)."""
    responses = {"Q-NET-UPLINK": "Switched to Secondary 4G Backup Dongle"}
    result = evaluate_telemetry(_report(loss=2.7, responses=responses))
    assert result.verdict == Verdict.CRITICAL
    assert result.can_start_session is False


def test_fan_claim_still_helps_degraded_snr():
    """Remediation credit still applies to a DEGRADED reading (15 dB + 6 dB = 21 dB)."""
    result = evaluate_telemetry(_report(snr_db=15.0, responses={"Q-AUDIO-FAN": "Fan Turned Off"}))
    assert result.verdict == Verdict.OPTIMAL
    assert any("REMEDIATION_CONFIRMED" in code for code in result.reason_codes)
