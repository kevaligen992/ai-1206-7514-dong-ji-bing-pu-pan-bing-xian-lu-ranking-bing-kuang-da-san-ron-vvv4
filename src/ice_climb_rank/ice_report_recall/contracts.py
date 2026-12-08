"""Contracts for ice-condition report submission, withdrawal adjudication, and score recall."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

REPORT_STATUS_ACTIVE = "ACTIVE"
REPORT_STATUS_WITHDRAWN = "WITHDRAWN"

READING_QUALITY_OK = "OK"
READING_QUALITY_FAULTY = "FAULTY"
READING_QUALITY_SUSPECT = "SUSPECT"

# Adjudication decisions for a pitch's evidence provenance.
VERDICT_RANKABLE = "RANKABLE"
VERDICT_REVOKED = "REVOKED"
VERDICT_QUARANTINED = "QUARANTINED"
VERDICT_UNTRACKED = "UNTRACKED"

# Reason / error codes (also mirrored in docs/SPEC.md error table).
REASON_OK = "OK"
REASON_UNTRACKED = "NO_REPORT_READING"
REASON_INDEPENDENT_READING = "USABLE_INDEPENDENT_READING"
REASON_ALL_SCORES_REVOKED = "ALL_OLD_SCORES_REVOKED_BY_REPORT_WITHDRAWAL"
REASON_FAULTY_READING = "FAULTY_READING_QUARANTINED"
REASON_WITHDRAWN_AND_FAULTY = "WITHDRAWN_REPORT_AND_FAULTY_READING"
REASON_NO_USABLE_SCORE = "NO_USABLE_SCORE_ATTESTATION"

ERR_INVALID_REPORT = "INVALID_ICE_REPORT"
ERR_REPORT_NOT_FOUND = "ICE_REPORT_NOT_FOUND"
ERR_REPORT_DUPLICATE = "ICE_REPORT_DUPLICATE"
ERR_REPORT_ALREADY_WITHDRAWN = "ICE_REPORT_ALREADY_WITHDRAWN"
ERR_LATE_RECORD_AFTER_WITHDRAWAL = "LATE_RECORD_AFTER_WITHDRAWAL"
ERR_DUPLICATE_READING = "DUPLICATE_READING"


class IceReportRecallError(ValueError):
    """Base error for ice-condition report governance operations."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class ReportReading:
    """A single per-pitch reading / old safety-score attestation inside a report."""

    reading_id: str
    pitch_id: str
    report_id: str = ""
    source_id: str = ""
    received_at_utc: str = ""
    observed_at_utc: str | None = None
    quality: str = READING_QUALITY_OK
    faulty: bool = False
    features: dict[str, float] = field(default_factory=dict)
    safety_logit: float | None = None
    safety_prob: float | None = None
    note: str = ""

    @property
    def is_faulty(self) -> bool:
        return bool(self.faulty) or self.quality.upper() == READING_QUALITY_FAULTY

    def to_dict(self) -> dict[str, Any]:
        return {
            "reading_id": self.reading_id,
            "report_id": self.report_id,
            "pitch_id": self.pitch_id,
            "source_id": self.source_id or self.report_id,
            "received_at_utc": self.received_at_utc,
            "observed_at_utc": self.observed_at_utc,
            "quality": self.quality,
            "faulty": self.is_faulty,
            "features": {k: float(v) for k, v in self.features.items()},
            "safety_logit": self.safety_logit,
            "safety_prob": self.safety_prob,
            "note": self.note,
        }


@dataclass(frozen=True)
class IceConditionReport:
    """An ice-condition report bundling one or more pitch readings."""

    report_id: str
    status: str
    submitted_at_utc: str
    author: str = ""
    source: str = ""
    withdrawn_at_utc: str | None = None
    withdrawn_by: str | None = None
    withdraw_reason: str | None = None
    readings: tuple[ReportReading, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "status": self.status,
            "submitted_at_utc": self.submitted_at_utc,
            "author": self.author,
            "source": self.source,
            "withdrawn_at_utc": self.withdrawn_at_utc,
            "withdrawn_by": self.withdrawn_by,
            "withdraw_reason": self.withdraw_reason,
            "readings": [r.to_dict() for r in self.readings],
        }


@dataclass(frozen=True)
class ReadingIngestReceipt:
    """Result of ingesting one (possibly late) reading record."""

    accepted: bool
    reason_code: str
    reading_id: str
    report_id: str
    pitch_id: str
    received_at_utc: str
    record_seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reason_code": self.reason_code,
            "reading_id": self.reading_id,
            "report_id": self.report_id,
            "pitch_id": self.pitch_id,
            "received_at_utc": self.received_at_utc,
            "record_seq": self.record_seq,
        }


@dataclass(frozen=True)
class WithdrawalReceipt:
    """Outcome of withdrawing a report and adjudicating its old scores."""

    report_id: str
    action: str
    withdrawn_at_utc: str
    withdrawn_by: str
    reason: str
    affected_pitch_ids: tuple[str, ...]
    revoked_reading_ids: tuple[str, ...]
    still_usable_pitch_ids: tuple[str, ...]
    tombstone_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "action": self.action,
            "withdrawn_at_utc": self.withdrawn_at_utc,
            "withdrawn_by": self.withdrawn_by,
            "reason": self.reason,
            "affected_pitch_ids": list(self.affected_pitch_ids),
            "revoked_reading_ids": list(self.revoked_reading_ids),
            "still_usable_pitch_ids": list(self.still_usable_pitch_ids),
            "tombstone_rows": self.tombstone_rows,
        }


@dataclass(frozen=True)
class PitchScoreVerdict:
    """Per-pitch verdict: which old scores remain usable for the current ranking."""

    pitch_id: str
    decision: str
    reason_code: str
    rankable: bool
    usable_reading_ids: tuple[str, ...] = field(default_factory=tuple)
    revoked_reading_ids: tuple[str, ...] = field(default_factory=tuple)
    faulty_reading_ids: tuple[str, ...] = field(default_factory=tuple)
    independent_source_ids: tuple[str, ...] = field(default_factory=tuple)
    best_reading_id: str | None = None
    attested_safety_prob: float | None = None
    inline_faulty: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "rankable": self.rankable,
            "usable_reading_ids": list(self.usable_reading_ids),
            "revoked_reading_ids": list(self.revoked_reading_ids),
            "faulty_reading_ids": list(self.faulty_reading_ids),
            "independent_source_ids": list(self.independent_source_ids),
            "best_reading_id": self.best_reading_id,
            "attested_safety_prob": self.attested_safety_prob,
            "inline_faulty": self.inline_faulty,
        }


@dataclass(frozen=True)
class ScoreAdjudication:
    """System adjudication of every candidate pitch's score provenance."""

    as_of_utc: str
    pitch_ids: tuple[str, ...]
    verdicts: tuple[PitchScoreVerdict, ...]
    withdrawn_report_ids: tuple[str, ...]

    def verdict_for(self, pitch_id: str) -> PitchScoreVerdict | None:
        for verdict in self.verdicts:
            if verdict.pitch_id == pitch_id:
                return verdict
        return None

    @property
    def rankable_pitch_ids(self) -> tuple[str, ...]:
        return tuple(v.pitch_id for v in self.verdicts if v.rankable)

    @property
    def blocked_pitch_ids(self) -> tuple[str, ...]:
        return tuple(v.pitch_id for v in self.verdicts if not v.rankable and v.decision != VERDICT_UNTRACKED)

    def summary(self) -> dict[str, int]:
        counts = {
            VERDICT_RANKABLE: 0,
            VERDICT_REVOKED: 0,
            VERDICT_QUARANTINED: 0,
            VERDICT_UNTRACKED: 0,
        }
        for verdict in self.verdicts:
            counts[verdict.decision] = counts.get(verdict.decision, 0) + 1
        return {
            "total_pitches": len(self.verdicts),
            "rankable": counts[VERDICT_RANKABLE],
            "revoked": counts[VERDICT_REVOKED],
            "quarantined": counts[VERDICT_QUARANTINED],
            "untracked": counts[VERDICT_UNTRACKED],
            "withdrawn_reports": len(self.withdrawn_report_ids),
            "blocked_pitches": len(self.blocked_pitch_ids),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_utc": self.as_of_utc,
            "pitch_ids": list(self.pitch_ids),
            "summary": self.summary(),
            "withdrawn_report_ids": list(self.withdrawn_report_ids),
            "rankable_pitch_ids": list(self.rankable_pitch_ids),
            "blocked_pitch_ids": list(self.blocked_pitch_ids),
            "verdicts": [v.to_dict() for v in self.verdicts],
        }


@dataclass(frozen=True)
class GovernanceBlock:
    """Pipeline-facing mask decision for one raw candidate pitch."""

    pitch_id: str
    blocked: bool
    reason_code: str
    source: str = "report_governance"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "blocked": self.blocked,
            "reason_code": self.reason_code,
            "source": self.source,
        }
