"""Pydantic v2 data models, validations, and schemas for Adalat-Pulse.

Incorporates the 4-tier Prompt Pyramid architecture:
1. Level 1: Operational Outcome Guarantee (Zero-Word-Drop Koyal Transcription)
2. Level 2: Autonomous Environmental Telemetry Survey
3. Level 3: Interactive Operator Interview & Remediation Dialogue
4. Level 4: Golden Standard Exemplar Comparison
"""

import re
import unicodedata
from enum import Enum
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from pydantic import BaseModel, Field, field_validator, model_validator


# Courtroom IDs look like DL-HC-CRT04: <state>-<tier>-<unit>, ASCII only.
COURTROOM_ID_PATTERN = re.compile(r"^[A-Z]{2}-[A-Z]{2,4}-[A-Z0-9]{2,12}$")


def clean_text(value: str) -> str:
    """NFKC-normalizes text and drops control/format characters (e.g. BEL, zero-width space)."""
    value = unicodedata.normalize("NFKC", value)
    return "".join(ch for ch in value if unicodedata.category(ch)[0] != "C").strip()


def normalize_courtroom_id(value: str) -> str:
    """Normalizes a courtroom ID and rejects anything outside the strict ASCII pattern."""
    cleaned = clean_text(value).upper()
    if not COURTROOM_ID_PATTERN.fullmatch(cleaned):
        raise ValueError("courtroom_id must look like DL-HC-CRT04 (letters, digits and two hyphens).")
    return cleaned


class Verdict(str, Enum):
    OPTIMAL = "OPTIMAL"
    DEGRADED = "DEGRADED"
    CRITICAL = "CRITICAL"


class StateCode(str, Enum):
    AP = "AP"  # Andhra Pradesh
    BR = "BR"  # Bihar
    DL = "DL"  # Delhi
    HR = "HR"  # Haryana
    KA = "KA"  # Karnataka
    KL = "KL"  # Kerala
    MP = "MP"  # Madhya Pradesh
    OD = "OD"  # Odisha
    PB = "PB"  # Punjab
    RJ = "RJ"  # Rajasthan
    SK = "SK"  # Sikkim


class CourtroomTier(str, Enum):
    HIGH_COURT = "HIGH_COURT"
    DISTRICT_COURT = "DISTRICT_COURT"
    TALUKA_COURT = "TALUKA_COURT"


class IncidentSeverity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class NetworkMetrics(BaseModel):
    """Network performance metrics measured during 5-second diagnostic probe."""
    # WHY: allow_inf_nan=False -- NaN fails every `<`/`>` gate comparison and would silently pass a breach.
    latency_ms: float = Field(..., ge=0.0, le=600000.0, allow_inf_nan=False, description="Round-trip latency in milliseconds")
    jitter_ms: float = Field(..., ge=0.0, le=600000.0, allow_inf_nan=False, description="Packet arrival jitter in milliseconds")
    packet_loss_pct: float = Field(..., ge=0.0, le=100.0, allow_inf_nan=False, description="Packet loss percentage (0.0 to 100.0)")
    ws_rtt_ms: float = Field(..., ge=0.0, le=600000.0, allow_inf_nan=False, description="WebSocket keepalive round-trip time in milliseconds")

    @field_validator("packet_loss_pct")
    @classmethod
    def validate_packet_loss(cls, v: float) -> float:
        if v < 0.0 or v > 100.0:
            raise ValueError("Packet loss percentage must be between 0.0 and 100.0")
        return round(v, 2)


class HardwareMetrics(BaseModel):
    """Hardware audio readiness metrics for Koyal Indic ASR."""
    mic_sample_rate_hz: int = Field(..., gt=0, le=768000, description="Audio input hardware sample rate in Hz (e.g. 16000 or 48000)")
    snr_db: float = Field(..., ge=-60.0, le=120.0, allow_inf_nan=False, description="Audio Signal-to-Noise Ratio in decibels (ambient noise floor)")
    mic_device_name: str = Field(default="Default Audio Capture Device", min_length=1, max_length=256, description="Audio device name")
    audio_clarity_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0, allow_inf_nan=False, description="Measured spectral voice clarity percentage (0-100)")
    audio_source_id: Optional[str] = Field(default=None, max_length=64, description="Active audio stream or mic source identifier")

    @field_validator("mic_device_name")
    @classmethod
    def sanitize_device_name(cls, v: str) -> str:
        cleaned = clean_text(v)
        if not cleaned:
            return "Unknown Audio Device"
        return cleaned[:100]

    @field_validator("audio_source_id")
    @classmethod
    def sanitize_audio_source_id(cls, v: Optional[str]) -> Optional[str]:
        return clean_text(v) if v is not None else None


# Level 4: Golden Standard Exemplar Profile
class GoldenBaselineProfile(BaseModel):
    """Certified 'What Good Looks Like' exemplar benchmark profile."""
    profile_id: str
    title: str
    courtroom_tier: CourtroomTier
    target_latency_ms: float
    target_packet_loss_pct: float
    target_jitter_ms: float
    target_ws_rtt_ms: float
    target_snr_db: float
    required_sample_rate_hz: int
    hardware_stack: str


class GoldenAlignmentScore(BaseModel):
    """Comparison metric scoring live telemetry against a certified Golden Exemplar."""
    profile_id: str
    profile_title: str
    alignment_pct: float = Field(..., ge=0.0, le=100.0, description="Percentage match to Golden Standard")
    latency_delta_ms: float
    packet_loss_delta_pct: float
    snr_delta_db: float
    jitter_delta_ms: float = 0.0
    gate_scores: Dict[str, float] = Field(default_factory=dict)
    summary: str


# Level 3: Interactive Operator Interview & Remediation Dialogue
class OperatorInterviewQuestion(BaseModel):
    """Targeted clarifying question generated when telemetry is degraded or ambiguous."""
    question_id: str
    prompt: str
    category: str  # ACOUSTIC_NOISE, NETWORK_UPLINK, HARDWARE_SELECTION
    options: List[str]
    remediation_advice: str


class InterviewResponseRequest(BaseModel):
    """Technician feedback submitted during pre-flight interview wizard."""
    courtroom_id: str = Field(..., min_length=3, max_length=64)
    question_id: str = Field(..., min_length=1, max_length=64)
    selected_option: str = Field(..., min_length=1, max_length=200)
    remediation_applied: bool = False
    original_report: "TelemetryReportRequest"

    @field_validator("courtroom_id")
    @classmethod
    def normalize_id(cls, v: str) -> str:
        return normalize_courtroom_id(v)

    @field_validator("question_id", "selected_option")
    @classmethod
    def sanitize_text(cls, v: str) -> str:
        return clean_text(v)

    @model_validator(mode="after")
    def ids_must_match(self) -> "InterviewResponseRequest":
        if self.courtroom_id != self.original_report.courtroom_id:
            raise ValueError("courtroom_id must match original_report.courtroom_id.")
        return self


class TelemetryReportRequest(BaseModel):
    """Courtroom Pre-Flight Diagnostic Report payload submitted to gateway."""
    courtroom_id: str = Field(..., min_length=3, max_length=64, description="Unique courtroom identifier (e.g. DL-HC-CRT04)")
    state: StateCode = Field(..., description="Two-letter Indian state code")
    bench_name: str = Field(..., min_length=2, max_length=128, description="Court bench description")
    network: NetworkMetrics
    hardware: HardwareMetrics
    golden_profile_id: Optional[str] = Field(default="GOLDEN-HC-FIBER", max_length=64)
    interview_responses: Optional[Dict[str, str]] = None
    client_timestamp: Optional[datetime] = None
    idempotency_key: Optional[str] = Field(default=None, max_length=128, description="Unique client idempotency token")
    app_version: str = Field(default="1.0.0", max_length=16)

    @field_validator("courtroom_id")
    @classmethod
    def uppercase_courtroom_id(cls, v: str) -> str:
        return normalize_courtroom_id(v)

    @field_validator("bench_name")
    @classmethod
    def sanitize_bench_name(cls, v: str) -> str:
        cleaned = clean_text(v)
        if len(cleaned) < 2:
            raise ValueError("bench_name must contain at least 2 visible characters.")
        return cleaned

    @field_validator("interview_responses")
    @classmethod
    def bound_interview_responses(cls, v: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        if v is None:
            return v
        if len(v) > 10:
            raise ValueError("interview_responses accepts at most 10 answers.")
        cleaned: Dict[str, str] = {}
        for key, answer in v.items():
            if len(key) > 64 or len(answer) > 200:
                raise ValueError("interview_responses keys must be <= 64 chars and answers <= 200 chars.")
            cleaned[clean_text(key)] = clean_text(answer)
        return cleaned

    @model_validator(mode="after")
    def courtroom_prefix_matches_state(self) -> "TelemetryReportRequest":
        # WHY: state-scoped RBAC checks `state`; a DL token must not write an RJ courtroom.
        if not self.courtroom_id.startswith(f"{self.state.value}-"):
            raise ValueError("courtroom_id prefix must match state (e.g. DL-HC-CRT04 for DL).")
        return self


class EvaluationResult(BaseModel):
    """Deterministic evaluation verdict, reasoning, golden alignment, and pending questions."""
    verdict: Verdict
    can_start_session: bool
    reason_codes: List[str] = Field(default_factory=list)
    summary: str
    metrics: Dict[str, Any] = Field(default_factory=dict)
    golden_alignment: Optional[GoldenAlignmentScore] = None
    pending_questions: List[OperatorInterviewQuestion] = Field(default_factory=list)


class TelemetryResponse(BaseModel):
    """Gateway ingestion response returned to courtroom client."""
    success: bool = True
    snapshot_id: int
    courtroom_id: str
    state: StateCode
    verdict: Verdict
    can_start_session: bool
    evaluation: EvaluationResult
    incident_id: Optional[str] = None
    # Delivery runs in the background outbox, so the response reports only what was queued.
    # alert_status: QUEUED (CRITICAL alert queued), NOT_CONFIGURED (no Slack/Linear set up), or None.
    alert_status: Optional[str] = None
    airtable_queued: bool = False
    created_at: str


class CourtroomStatusSummary(BaseModel):
    """Current live health snapshot for a single courtroom."""
    courtroom_id: str
    state: StateCode
    bench_name: str
    verdict: Verdict
    latency_ms: float
    packet_loss_pct: float
    snr_db: float
    can_start_session: bool
    last_ping: str
    incident_id: Optional[str] = None


class RegionalStats(BaseModel):
    """Aggregate statistics for an Indian partner state."""
    state: StateCode
    state_name: str
    total_courtrooms: int
    optimal_count: int
    degraded_count: int
    critical_count: int
    healthy_pct: float


class FleetStatusOverview(BaseModel):
    """Global CTO fleet telemetry overview across all 11 partner states."""
    total_active_courtrooms: int
    fleet_health_pct: float
    verdict_breakdown: Dict[str, int]
    regions: List[RegionalStats]
    recent_critical_incidents: int
    courtrooms: List[CourtroomStatusSummary] = Field(default_factory=list)
    last_updated: str
