"""Ice-condition report withdrawal governance.

When an ice-condition report is withdrawn, the system adjudicates which old
scores / readings remain usable for the current ranking:

* readings sourced from an ACTIVE report and not flagged faulty stay usable;
* readings belonging to a WITHDRAWN report have their scores revoked and are
  recorded as per-(report, pitch) tombstones;
* late records arriving after withdrawal are rejected at the gate and can
  never resurrect an affected pitch;
* the tombstone ledger lives in the shared SQLite WAL store (with in-memory
  degradation inherited from ``CragWalStore``) and is independent of crag
  policy versions, so policy rollback cannot restore revoked evidence.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence

from ..crag_wal_store import CragWalStore
from .contracts import (
    ERR_DUPLICATE_READING,
    ERR_INVALID_REPORT,
    ERR_LATE_RECORD_AFTER_WITHDRAWAL,
    ERR_REPORT_DUPLICATE,
    ERR_REPORT_NOT_FOUND,
    READING_QUALITY_FAULTY,
    READING_QUALITY_OK,
    REPORT_STATUS_ACTIVE,
    REPORT_STATUS_WITHDRAWN,
    REASON_ALL_SCORES_REVOKED,
    REASON_FAULTY_READING,
    REASON_INDEPENDENT_READING,
    REASON_NO_USABLE_SCORE,
    REASON_OK,
    REASON_UNTRACKED,
    REASON_WITHDRAWN_AND_FAULTY,
    IceReportRecallError,
    IceConditionReport,
    PitchScoreVerdict,
    ReadingIngestReceipt,
    ReportReading,
    ScoreAdjudication,
    WithdrawalReceipt,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_utc(raw: str | datetime | None, *, default: str | None = None) -> str:
    """Normalize an ISO-8601 timestamp (Z / offsets) to a UTC ``...Z`` string."""
    if raw is None or raw == "":
        if default is not None:
            return default
        return utc_now_iso()
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        if not text:
            return default if default is not None else utc_now_iso()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise IceReportRecallError(ERR_INVALID_REPORT, f"non-finite numeric value: {value!r}")
    return number


class IceReportRecallService:
    """Durable report registry, withdrawal tombstones, and score adjudication."""

    def __init__(self, store: CragWalStore | None = None) -> None:
        self._store = store or CragWalStore(":memory:")
        self._ensure_schema()

    # ------------------------------------------------------------------ schema
    def _ensure_schema(self) -> None:
        def _ddl(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ice_condition_reports (
                    report_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    submitted_at_utc TEXT NOT NULL,
                    withdrawn_at_utc TEXT,
                    withdrawn_by TEXT,
                    withdraw_reason TEXT,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ice_report_readings (
                    reading_id TEXT PRIMARY KEY,
                    report_id TEXT NOT NULL,
                    pitch_id TEXT NOT NULL,
                    source_id TEXT NOT NULL DEFAULT '',
                    received_at_utc TEXT NOT NULL,
                    observed_at_utc TEXT,
                    quality TEXT NOT NULL DEFAULT 'OK',
                    faulty INTEGER NOT NULL DEFAULT 0,
                    features_json TEXT NOT NULL DEFAULT '{}',
                    safety_logit REAL,
                    safety_prob REAL,
                    note TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (report_id) REFERENCES ice_condition_reports(report_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ice_report_tombstones (
                    report_id TEXT NOT NULL,
                    pitch_id TEXT NOT NULL,
                    withdrawn_at_utc TEXT NOT NULL,
                    withdrawn_by TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL,
                    revoked_reading_ids_json TEXT NOT NULL,
                    PRIMARY KEY (report_id, pitch_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ice_report_rejected_records (
                    record_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id TEXT NOT NULL DEFAULT '',
                    reading_id TEXT NOT NULL DEFAULT '',
                    pitch_id TEXT NOT NULL DEFAULT '',
                    reason_code TEXT NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ice_readings_pitch ON ice_report_readings(pitch_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ice_readings_report ON ice_report_readings(report_id)"
            )

        self._store.run_immediate(_ddl)

    @property
    def store(self) -> CragWalStore:
        return self._store

    # ------------------------------------------------------------- parsing
    def _parse_reading(
        self, raw: dict[str, Any], *, report_id: str, index: int, default_received: str
    ) -> ReportReading:
        pitch_id = str(raw.get("pitch_id", "")).strip()
        if not pitch_id:
            raise IceReportRecallError(ERR_INVALID_REPORT, f"reading #{index} missing pitch_id")
        reading_id = str(raw.get("reading_id") or raw.get("id") or f"{report_id}:RD:{index}").strip()
        quality = str(raw.get("quality") or READING_QUALITY_OK).strip().upper()
        faulty = bool(raw.get("faulty", False)) or quality == READING_QUALITY_FAULTY
        features_raw = raw.get("features") or raw.get("feature_values") or {}
        if not isinstance(features_raw, dict):
            raise IceReportRecallError(
                ERR_INVALID_REPORT, f"reading {reading_id} features must be an object"
            )
        features: dict[str, float] = {}
        for key, value in features_raw.items():
            coerced = _coerce_optional_float(value)
            if coerced is not None:
                features[str(key)] = coerced
        received = normalize_utc(raw.get("received_at_utc") or raw.get("arrived_at_utc"),
                                 default=default_received)
        observed = raw.get("observed_at_utc")
        observed_iso = normalize_utc(observed) if observed else None
        return ReportReading(
            reading_id=reading_id,
            pitch_id=pitch_id,
            report_id=report_id,
            source_id=str(raw.get("source_id") or raw.get("source") or report_id).strip(),
            received_at_utc=received,
            observed_at_utc=observed_iso,
            quality=quality,
            faulty=faulty,
            features=features,
            safety_logit=_coerce_optional_float(raw.get("safety_logit")),
            safety_prob=_coerce_optional_float(raw.get("safety_prob") or raw.get("safety_score")),
            note=str(raw.get("note", "") or ""),
        )

    def _parse_report(self, raw: dict[str, Any]) -> tuple[IceConditionReport, tuple[ReportReading, ...]]:
        if not isinstance(raw, dict):
            raise IceReportRecallError(ERR_INVALID_REPORT, "report payload must be an object")
        report_id = str(raw.get("report_id") or raw.get("id") or "").strip()
        if not report_id:
            raise IceReportRecallError(ERR_INVALID_REPORT, "report missing report_id")
        submitted = normalize_utc(
            raw.get("submitted_at_utc") or raw.get("created_at_utc") or raw.get("observed_at_utc")
        )
        readings_raw = raw.get("readings") or raw.get("records") or []
        if not isinstance(readings_raw, list):
            raise IceReportRecallError(ERR_INVALID_REPORT, "report readings must be a list")
        readings = tuple(
            self._parse_reading(item, report_id=report_id, index=i + 1, default_received=submitted)
            for i, item in enumerate(readings_raw)
            if isinstance(item, dict)
        )
        report = IceConditionReport(
            report_id=report_id,
            status=REPORT_STATUS_ACTIVE,
            submitted_at_utc=submitted,
            author=str(raw.get("author") or raw.get("reporter") or ""),
            source=str(raw.get("source") or raw.get("station_id") or raw.get("source_id") or ""),
            readings=readings,
        )
        return report, readings

    # ------------------------------------------------------------- writes
    def submit_report(
        self,
        report: dict[str, Any] | IceConditionReport,
        *,
        on_duplicate: str = "error",
    ) -> IceConditionReport:
        """Register a new active report with its readings.

        ``on_duplicate='skip'`` returns the already-stored report unchanged
        (used by idempotent scenario replay over a shared database).
        """
        if isinstance(report, IceConditionReport):
            parsed = report
            readings = report.readings
            payload = report.to_dict()
        else:
            parsed, readings = self._parse_report(report)
            payload = dict(report)

        existing = self._store.fetch_one(
            "SELECT report_id, status FROM ice_condition_reports WHERE report_id = ?",
            (parsed.report_id,),
        )
        if existing is not None:
            if on_duplicate == "skip":
                return self.get_report(parsed.report_id)  # type: ignore[return-value]
            raise IceReportRecallError(
                ERR_REPORT_DUPLICATE,
                f"Report {parsed.report_id} already exists (status={existing['status']})",
                {"report_id": parsed.report_id, "status": existing["status"]},
            )

        report_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO ice_condition_reports (
                    report_id, status, author, source, submitted_at_utc,
                    withdrawn_at_utc, withdrawn_by, withdraw_reason, payload_json
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                """,
                (
                    parsed.report_id,
                    parsed.status,
                    parsed.author,
                    parsed.source,
                    parsed.submitted_at_utc,
                    report_json,
                ),
            )
            for reading in readings:
                conn.execute(
                    """
                    INSERT INTO ice_report_readings (
                        reading_id, report_id, pitch_id, source_id, received_at_utc,
                        observed_at_utc, quality, faulty, features_json,
                        safety_logit, safety_prob, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reading.reading_id,
                        reading.report_id or parsed.report_id,
                        reading.pitch_id,
                        reading.source_id,
                        reading.received_at_utc,
                        reading.observed_at_utc,
                        reading.quality,
                        1 if reading.is_faulty else 0,
                        json.dumps(reading.features, ensure_ascii=False, sort_keys=True),
                        reading.safety_logit,
                        reading.safety_prob,
                        reading.note,
                    ),
                )

        self._store.run_immediate(_insert)
        return self.get_report(parsed.report_id)  # type: ignore[return-value]

    def ingest_reading(self, raw: dict[str, Any], *, strict: bool = False) -> ReadingIngestReceipt:
        """Ingest one reading record.

        Records whose report has already been withdrawn are rejected and
        quarantined in ``ice_report_rejected_records``; they are never merged
        into the usable reading ledger.
        """
        if not isinstance(raw, dict):
            raise IceReportRecallError(ERR_INVALID_REPORT, "reading payload must be an object")
        report_id = str(raw.get("report_id", "")).strip()
        pitch_id = str(raw.get("pitch_id", "")).strip()
        reading_id = str(raw.get("reading_id") or raw.get("id") or "").strip()
        if not report_id or not pitch_id or not reading_id:
            raise IceReportRecallError(
                ERR_INVALID_REPORT,
                "late reading requires report_id, pitch_id and reading_id",
            )
        received = normalize_utc(raw.get("received_at_utc") or raw.get("arrived_at_utc"))

        report_row = self._store.fetch_one(
            "SELECT report_id, status FROM ice_condition_reports WHERE report_id = ?",
            (report_id,),
        )

        def _reject(reason_code: str) -> ReadingIngestReceipt:
            def _insert(conn: sqlite3.Connection) -> int:
                cur = conn.execute(
                    """
                    INSERT INTO ice_report_rejected_records (
                        report_id, reading_id, pitch_id, reason_code, received_at_utc, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_id,
                        reading_id,
                        pitch_id,
                        reason_code,
                        received,
                        json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str),
                    ),
                )
                return int(cur.lastrowid)

            seq = self._store.run_immediate(_insert)
            receipt = ReadingIngestReceipt(
                accepted=False,
                reason_code=reason_code,
                reading_id=reading_id,
                report_id=report_id,
                pitch_id=pitch_id,
                received_at_utc=received,
                record_seq=seq,
            )
            if strict:
                raise IceReportRecallError(reason_code, f"Record {reading_id} rejected: {reason_code}")
            return receipt

        if report_row is None:
            return _reject(ERR_REPORT_NOT_FOUND)
        if str(report_row["status"]) == REPORT_STATUS_WITHDRAWN:
            return _reject(ERR_LATE_RECORD_AFTER_WITHDRAWAL)

        dup = self._store.fetch_one(
            "SELECT reading_id FROM ice_report_readings WHERE reading_id = ?", (reading_id,)
        )
        if dup is not None:
            return _reject(ERR_DUPLICATE_READING)

        reading = self._parse_reading(
            raw, report_id=report_id, index=1, default_received=received
        )

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO ice_report_readings (
                    reading_id, report_id, pitch_id, source_id, received_at_utc,
                    observed_at_utc, quality, faulty, features_json,
                    safety_logit, safety_prob, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reading.reading_id,
                    report_id,
                    reading.pitch_id,
                    reading.source_id,
                    reading.received_at_utc,
                    reading.observed_at_utc,
                    reading.quality,
                    1 if reading.is_faulty else 0,
                    json.dumps(reading.features, ensure_ascii=False, sort_keys=True),
                    reading.safety_logit,
                    reading.safety_prob,
                    reading.note,
                ),
            )

        self._store.run_immediate(_insert)
        return ReadingIngestReceipt(
            accepted=True,
            reason_code="READING_ACCEPTED",
            reading_id=reading.reading_id,
            report_id=report_id,
            pitch_id=pitch_id,
            received_at_utc=reading.received_at_utc,
        )

    def withdraw_report(
        self,
        report_id: str,
        *,
        withdrawn_by: str = "chief-guide",
        reason: str = "report_withdrawn",
        withdrawn_at_utc: str | None = None,
    ) -> WithdrawalReceipt:
        """Withdraw a report, revoke its old scores, and persist tombstones."""
        report_id = str(report_id).strip()
        when = normalize_utc(withdrawn_at_utc)
        report = self.get_report(report_id)
        if report is None:
            raise IceReportRecallError(
                ERR_REPORT_NOT_FOUND, f"Cannot withdraw unknown report {report_id}"
            )

        if report.status == REPORT_STATUS_WITHDRAWN:
            tombstones = self.list_tombstones(report_id=report_id)
            affected = tuple(sorted({t["pitch_id"] for t in tombstones}))
            revoked_ids = tuple(
                rid for t in tombstones for rid in t["revoked_reading_ids"]
            )
            adjudication = self.adjudicate(list(affected))
            still_usable = tuple(
                v.pitch_id for v in adjudication.verdicts if v.decision == "RANKABLE"
            )
            return WithdrawalReceipt(
                report_id=report_id,
                action="WITHDRAW_IDEMPOTENT",
                withdrawn_at_utc=report.withdrawn_at_utc or when,
                withdrawn_by=report.withdrawn_by or withdrawn_by,
                reason=report.withdraw_reason or reason,
                affected_pitch_ids=affected,
                revoked_reading_ids=revoked_ids,
                still_usable_pitch_ids=still_usable,
                tombstone_rows=len(tombstones),
            )

        readings = list(report.readings)
        by_pitch: dict[str, list[str]] = {}
        for reading in readings:
            by_pitch.setdefault(reading.pitch_id, []).append(reading.reading_id)

        def _commit(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE ice_condition_reports
                SET status = ?, withdrawn_at_utc = ?, withdrawn_by = ?, withdraw_reason = ?
                WHERE report_id = ?
                """,
                (REPORT_STATUS_WITHDRAWN, when, withdrawn_by, reason, report_id),
            )
            for pitch_id, reading_ids in sorted(by_pitch.items()):
                conn.execute(
                    """
                    INSERT INTO ice_report_tombstones (
                        report_id, pitch_id, withdrawn_at_utc, withdrawn_by,
                        reason, revoked_reading_ids_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(report_id, pitch_id) DO UPDATE SET
                        withdrawn_at_utc = excluded.withdrawn_at_utc,
                        withdrawn_by = excluded.withdrawn_by,
                        reason = excluded.reason,
                        revoked_reading_ids_json = excluded.revoked_reading_ids_json
                    """,
                    (
                        report_id,
                        pitch_id,
                        when,
                        withdrawn_by,
                        reason,
                        json.dumps(sorted(reading_ids), ensure_ascii=False, sort_keys=True),
                    ),
                )

        self._store.run_immediate(_commit)

        affected = tuple(sorted(by_pitch))
        revoked_ids = tuple(
            rid for pitch_id in sorted(by_pitch) for rid in sorted(by_pitch[pitch_id])
        )
        adjudication = self.adjudicate(list(affected), as_of_utc=when)
        still_usable = tuple(
            v.pitch_id for v in adjudication.verdicts if v.decision == "RANKABLE"
        )
        return WithdrawalReceipt(
            report_id=report_id,
            action="WITHDRAW",
            withdrawn_at_utc=when,
            withdrawn_by=withdrawn_by,
            reason=reason,
            affected_pitch_ids=affected,
            revoked_reading_ids=revoked_ids,
            still_usable_pitch_ids=still_usable,
            tombstone_rows=len(by_pitch),
        )

    # ------------------------------------------------------------ reads
    def _row_to_reading(self, row: dict[str, Any]) -> ReportReading:
        try:
            features = json.loads(row.get("features_json") or "{}")
        except json.JSONDecodeError:
            features = {}
        return ReportReading(
            reading_id=str(row["reading_id"]),
            pitch_id=str(row["pitch_id"]),
            report_id=str(row.get("report_id") or ""),
            source_id=str(row.get("source_id") or row.get("report_id") or ""),
            received_at_utc=str(row["received_at_utc"]),
            observed_at_utc=row.get("observed_at_utc"),
            quality=str(row.get("quality") or READING_QUALITY_OK),
            faulty=bool(row.get("faulty", 0)),
            features={str(k): float(v) for k, v in features.items()},
            safety_logit=row.get("safety_logit"),
            safety_prob=row.get("safety_prob"),
            note=str(row.get("note") or ""),
        )

    def get_report(self, report_id: str) -> IceConditionReport | None:
        row = self._store.fetch_one(
            "SELECT * FROM ice_condition_reports WHERE report_id = ?", (report_id,)
        )
        if row is None:
            return None
        reading_rows = self._store.fetch_all(
            "SELECT * FROM ice_report_readings WHERE report_id = ? ORDER BY received_at_utc, reading_id",
            (report_id,),
        )
        return IceConditionReport(
            report_id=str(row["report_id"]),
            status=str(row["status"]),
            submitted_at_utc=str(row["submitted_at_utc"]),
            author=str(row.get("author") or ""),
            source=str(row.get("source") or ""),
            withdrawn_at_utc=row.get("withdrawn_at_utc"),
            withdrawn_by=row.get("withdrawn_by"),
            withdraw_reason=row.get("withdraw_reason"),
            readings=tuple(self._row_to_reading(r) for r in reading_rows),
        )

    def list_reports(self) -> list[IceConditionReport]:
        rows = self._store.fetch_all(
            "SELECT report_id FROM ice_condition_reports ORDER BY submitted_at_utc, report_id"
        )
        return [rep for row in rows if (rep := self.get_report(str(row["report_id"]))) is not None]

    def list_tombstones(self, report_id: str | None = None) -> list[dict[str, Any]]:
        if report_id is None:
            rows = self._store.fetch_all(
                "SELECT * FROM ice_report_tombstones ORDER BY withdrawn_at_utc, report_id, pitch_id"
            )
        else:
            rows = self._store.fetch_all(
                "SELECT * FROM ice_report_tombstones WHERE report_id = ? ORDER BY pitch_id",
                (report_id,),
            )
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                revoked = json.loads(row.get("revoked_reading_ids_json") or "[]")
            except json.JSONDecodeError:
                revoked = []
            result.append(
                {
                    "report_id": str(row["report_id"]),
                    "pitch_id": str(row["pitch_id"]),
                    "withdrawn_at_utc": str(row["withdrawn_at_utc"]),
                    "withdrawn_by": str(row.get("withdrawn_by") or ""),
                    "reason": str(row["reason"]),
                    "revoked_reading_ids": list(revoked),
                }
            )
        return result

    def list_rejected_records(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._store.fetch_all(
            """
            SELECT * FROM ice_report_rejected_records
            ORDER BY record_seq DESC LIMIT ?
            """,
            (int(limit),),
        )
        return [dict(row) for row in rows]

    def withdrawn_report_ids(self) -> tuple[str, ...]:
        rows = self._store.fetch_all(
            "SELECT report_id FROM ice_condition_reports WHERE status = ? ORDER BY withdrawn_at_utc",
            (REPORT_STATUS_WITHDRAWN,),
        )
        return tuple(str(r["report_id"]) for r in rows)

    def stats(self) -> dict[str, int]:
        def _count(table: str, where: str = "") -> int:
            row = self._store.fetch_one(f"SELECT COUNT(*) AS n FROM {table} {where}")
            return int(row["n"]) if row else 0

        return {
            "reports": _count("ice_condition_reports"),
            "withdrawn_reports": _count(
                "ice_condition_reports", f"WHERE status = '{REPORT_STATUS_WITHDRAWN}'"
            ),
            "readings": _count("ice_report_readings"),
            "tombstones": _count("ice_report_tombstones"),
            "rejected_records": _count("ice_report_rejected_records"),
        }

    # -------------------------------------------------------- adjudication
    def _verdict_for_rows(self, pitch_id: str, rows: Sequence[dict[str, Any]]) -> PitchScoreVerdict:
        usable_rows: list[dict[str, Any]] = []
        revoked_rows: list[dict[str, Any]] = []
        faulty_rows: list[dict[str, Any]] = []
        for row in rows:
            faulty = bool(row.get("faulty", 0)) or str(row.get("quality", "")).upper() == READING_QUALITY_FAULTY
            status = str(row.get("report_status") or REPORT_STATUS_ACTIVE)
            if status == REPORT_STATUS_WITHDRAWN:
                revoked_rows.append(row)
                if faulty:
                    faulty_rows.append(row)
            elif faulty:
                faulty_rows.append(row)
            else:
                usable_rows.append(row)

        usable_ids = tuple(str(r["reading_id"]) for r in usable_rows)
        revoked_ids = tuple(str(r["reading_id"]) for r in revoked_rows)
        faulty_ids = tuple(str(r["reading_id"]) for r in faulty_rows)
        sources = tuple(
            sorted(
                {
                    str(r.get("source_id") or r.get("report_id") or "")
                    for r in usable_rows
                    if str(r.get("source_id") or r.get("report_id") or "")
                }
            )
        )

        best_id: str | None = None
        attested_prob: float | None = None
        if usable_rows:
            best = sorted(
                usable_rows,
                key=lambda r: (str(r.get("received_at_utc", "")), str(r["reading_id"])),
                reverse=True,
            )[0]
            best_id = str(best["reading_id"])
            prob = best.get("safety_prob")
            attested_prob = float(prob) if prob is not None else None
            return PitchScoreVerdict(
                pitch_id=pitch_id,
                decision="RANKABLE",
                reason_code=REASON_INDEPENDENT_READING,
                rankable=True,
                usable_reading_ids=usable_ids,
                revoked_reading_ids=revoked_ids,
                faulty_reading_ids=faulty_ids,
                independent_source_ids=sources,
                best_reading_id=best_id,
                attested_safety_prob=attested_prob,
            )

        if revoked_rows and faulty_rows:
            decision, reason = "REVOKED", REASON_WITHDRAWN_AND_FAULTY
        elif revoked_rows:
            decision, reason = "REVOKED", REASON_ALL_SCORES_REVOKED
        elif faulty_rows:
            decision, reason = "QUARANTINED", REASON_FAULTY_READING
        else:
            decision, reason = "REVOKED", REASON_NO_USABLE_SCORE

        return PitchScoreVerdict(
            pitch_id=pitch_id,
            decision=decision,
            reason_code=reason,
            rankable=False,
            usable_reading_ids=(),
            revoked_reading_ids=revoked_ids,
            faulty_reading_ids=faulty_ids,
            independent_source_ids=(),
            best_reading_id=None,
            attested_safety_prob=None,
        )

    def adjudicate(
        self,
        pitch_ids: Sequence[str] | None = None,
        *,
        as_of_utc: str | None = None,
    ) -> ScoreAdjudication:
        """Decide per pitch which stored old scores may feed the current run."""
        as_of = normalize_utc(as_of_utc)
        if pitch_ids is None:
            id_rows = self._store.fetch_all(
                "SELECT DISTINCT pitch_id FROM ice_report_readings ORDER BY pitch_id"
            )
            ids: tuple[str, ...] = tuple(str(r["pitch_id"]) for r in id_rows)
        else:
            seen: set[str] = set()
            ids = tuple(
                str(pid).strip()
                for pid in pitch_ids
                if str(pid).strip() and not (str(pid).strip() in seen or seen.add(str(pid).strip()))
            )

        verdicts: list[PitchScoreVerdict] = []
        for pitch_id in ids:
            rows = self._store.fetch_all(
                """
                SELECT r.*, rep.status AS report_status
                FROM ice_report_readings r
                JOIN ice_condition_reports rep ON r.report_id = rep.report_id
                WHERE r.pitch_id = ?
                ORDER BY r.received_at_utc, r.reading_id
                """,
                (pitch_id,),
            )
            if not rows:
                verdicts.append(
                    PitchScoreVerdict(
                        pitch_id=pitch_id,
                        decision="UNTRACKED",
                        reason_code=REASON_UNTRACKED,
                        rankable=True,
                    )
                )
            else:
                verdicts.append(self._verdict_for_rows(pitch_id, rows))

        return ScoreAdjudication(
            as_of_utc=as_of,
            pitch_ids=ids,
            verdicts=tuple(verdicts),
            withdrawn_report_ids=self.withdrawn_report_ids(),
        )

    # ------------------------------------------------------- pipeline gate
    @staticmethod
    def inline_faulty(raw_pitch: dict[str, Any]) -> bool:
        """Detect an explicit fault marker carried by a candidate telemetry row."""
        if bool(raw_pitch.get("faulty_reading", False)) or bool(raw_pitch.get("reading_faulty", False)):
            return True
        for key in ("reading_quality", "telemetry_quality", "data_quality"):
            if str(raw_pitch.get(key, "")).strip().upper() == READING_QUALITY_FAULTY:
                return True
        return False

    def gate_pitch(
        self,
        raw_pitch: dict[str, Any],
        verdict: PitchScoreVerdict | None,
    ) -> tuple[bool, str, str]:
        """Return ``(blocked, reason_code, source)`` for one candidate pitch."""
        pitch_id = str(raw_pitch.get("pitch_id", ""))
        if self.inline_faulty(raw_pitch):
            return True, REASON_FAULTY_READING, "inline_fault_marker"
        if verdict is not None and verdict.decision in ("REVOKED", "QUARANTINED"):
            return True, verdict.reason_code, "report_withdrawal_ledger"
        return False, REASON_OK, "report_governance"

    # ----------------------------------------------------- scenario helper
    def apply_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """Apply an ordered scenario bundle: reports -> withdrawals -> late records.

        Order matters: late records are ingested *after* withdrawals so the
        tombstone gate is exercised exactly as in production. Accepts wrapped
        ``{"report": {...}}`` submissions and plain report-id strings in the
        withdrawal list.
        """
        submitted: list[dict[str, Any]] = []
        for report_raw in scenario.get("reports", []) or []:
            if isinstance(report_raw, dict) and isinstance(report_raw.get("reports"), list):
                bundle = report_raw["reports"]
            else:
                bundle = [report_raw]
            for item in bundle:
                if isinstance(item, dict) and isinstance(item.get("report"), dict):
                    item = item["report"]
                report = self.submit_report(item, on_duplicate="skip")
                submitted.append({"report_id": report.report_id, "status": report.status})

        withdrawals: list[dict[str, Any]] = []
        for item in scenario.get("withdrawals", []) or []:
            if isinstance(item, str):
                withdrawal = {"report_id": item}
            elif isinstance(item, dict):
                withdrawal = dict(item)
                withdrawal.setdefault(
                    "report_id", withdrawal.get("report_id") or withdrawal.get("id") or withdrawal.get("report")
                )
            else:
                continue
            receipt = self.withdraw_report(
                str(withdrawal.get("report_id", "")),
                withdrawn_by=str(
                    withdrawal.get("withdrawn_by") or withdrawal.get("actor") or "chief-guide"
                ),
                reason=str(withdrawal.get("reason") or "report_withdrawn"),
                withdrawn_at_utc=withdrawal.get("withdrawn_at_utc"),
            )
            withdrawals.append(receipt.to_dict())

        late_ingests: list[dict[str, Any]] = []
        for record in scenario.get("late_records", []) or []:
            receipt = self.ingest_reading(record)
            late_ingests.append(receipt.to_dict())

        pitch_ids = list(scenario.get("pitch_ids") or [])
        adjudication = self.adjudicate(pitch_ids or None)
        return {
            "submitted_reports": submitted,
            "withdrawals": withdrawals,
            "late_record_ingests": late_ingests,
            "rejected_record_count": len(self.list_rejected_records(limit=10000)),
            "adjudication": adjudication.to_dict(),
            "store_status": {
                "degraded": self._store.status.degraded,
                "fallback_reason": self._store.status.fallback_reason,
                "journal_mode": self._store.status.journal_mode,
            },
        }
