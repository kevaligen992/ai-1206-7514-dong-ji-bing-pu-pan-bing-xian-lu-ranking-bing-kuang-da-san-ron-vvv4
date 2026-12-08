from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .alpinist_ctx_prep import (
    AlpinistCtxPrepService,
    ClimberContext,
    ClimberContextInput,
    IcePitchSpec,
    PitchEligibilityDecision,
)
from .crag_policy_vault import CragPolicyVaultService, PolicyPublishReceipt, PolicyVersionSnapshot
from .crag_wal_store import CragWalStore
from .ice_ndcg_eval import EvalAggregateSummary, IceNdcgEvalService
from .icefall_rank_log import ChainVerificationReport, IcefallRankLogService
from .icegrade_div_mix import DiversityPolicySpec, IceGradeDivMixService
from .icethick_welford_norm import (
    IceFeatureRecord,
    IceThickWelfordNormService,
    WelfordFeatureSnapshot,
)
from .melt_age_rerank import MeltAgeRerankService
from .pitch_safety_ranker import PitchSafetyInput, PitchSafetyRankerService
from .ice_report_recall import IceReportRecallService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class IceClimbPipeline:
    """End-to-end orchestrator wiring all independent ice-climbing ranking subpackages."""

    def __init__(
        self,
        vault_db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
        report_recall: IceReportRecallService | None = None,
    ) -> None:
        root = _default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("ICE_CLIMB_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or os.environ.get("ICE_CLIMB_SAMPLE_DIR") or (root / "sample_data"))

        db_target = vault_db_path
        if db_target is None:
            db_target = os.environ.get("ICE_CLIMB_VAULT_DB") or ":memory:"
        self.store = CragWalStore(db_target)

        seed_policy = self._load_json_optional(self.config_dir / "crag_policy.json")
        seed_catalog = self._load_json_optional(self.config_dir / "icefall_pitches_seed.json")
        self.seed_pitches: list[dict[str, Any]] = list(
            (seed_catalog or {}).get("pitches", [])
        )

        self.ctx_prep = AlpinistCtxPrepService()
        self.welford_norm = IceThickWelfordNormService()
        self.safety_ranker = PitchSafetyRankerService()
        self.div_mix = IceGradeDivMixService()
        self.melt_rerank = MeltAgeRerankService()
        self.rank_log = IcefallRankLogService(store=self.store)
        self.policy_vault = CragPolicyVaultService(
            store=self.store,
            initial_policy=seed_policy,
            safety_ranker=self.safety_ranker,
            melt_reranker=self.melt_rerank,
            rank_logger=self.rank_log,
        )
        # Ice-condition report withdrawal / old-score adjudication ledger shares
        # the same WAL store so tombstones survive process restarts and are
        # independent of policy version rollbacks.
        self.report_recall = report_recall or IceReportRecallService(store=self.store)
        self.ndcg_eval = IceNdcgEvalService()
        self.baseline_snapshot: WelfordFeatureSnapshot | None = None
        if self.seed_pitches:
            self.baseline_snapshot = self._fit_welford_on_dicts(self.seed_pitches)

    # Naming aliases for callers that refer to the governance ledger by another name.
    @property
    def report_vault(self) -> IceReportRecallService:
        return self.report_recall

    @property
    def report_registry(self) -> IceReportRecallService:
        return self.report_recall

    @property
    def report_service(self) -> IceReportRecallService:
        return self.report_recall

    @property
    def ice_report_recall(self) -> IceReportRecallService:
        return self.report_recall

    # ------------------------------------------------- report governance facades
    def submit_ice_report(self, report: dict[str, Any], *, on_duplicate: str = "error") -> Any:
        return self.report_recall.submit_report(report, on_duplicate=on_duplicate)

    def withdraw_ice_report(
        self,
        report_id: str,
        *,
        withdrawn_by: str = "chief-guide",
        reason: str = "report_withdrawn",
        withdrawn_at_utc: str | None = None,
    ) -> Any:
        return self.report_recall.withdraw_report(
            report_id,
            withdrawn_by=withdrawn_by,
            reason=reason,
            withdrawn_at_utc=withdrawn_at_utc,
        )

    def adjudicate_report_scores(
        self, pitch_ids: Sequence[str] | None = None, *, as_of_utc: str | None = None
    ) -> Any:
        return self.report_recall.adjudicate(pitch_ids, as_of_utc=as_of_utc)

    @staticmethod
    def scenario_kwargs_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """Extract report-scenario bundles from a rank input payload.

        Accepts the canonical keys plus common aliases used by scenario files
        and API clients.
        """
        reports = payload.get("reports")
        if reports is None:
            reports = payload.get("ice_reports") or payload.get("report_submissions")
        withdrawals = payload.get("withdrawals")
        if withdrawals is None:
            withdrawals = payload.get("report_withdrawals") or payload.get("recalls")
        late_records = payload.get("late_records")
        if late_records is None:
            late_records = payload.get("late_readings") or payload.get("delayed_records")
        kwargs: dict[str, Any] = {}
        if isinstance(reports, list) and reports:
            kwargs["reports"] = reports
        if isinstance(withdrawals, list) and withdrawals:
            kwargs["withdrawals"] = withdrawals
        if isinstance(late_records, list) and late_records:
            kwargs["late_records"] = late_records
        return kwargs

    def _load_json_optional(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _to_feature_record(self, raw: dict[str, Any]) -> IceFeatureRecord:
        return IceFeatureRecord(
            pitch_id=str(raw["pitch_id"]),
            values={
                "ice_thickness_cm": float(raw.get("ice_thickness_cm", 45.0)),
                "ice_surface_temp_c": float(raw.get("ice_surface_temp_c", -8.0)),
                "slope_angle_deg": float(raw.get("slope_angle_deg", 70.0)),
                "elevation_m": float(raw.get("elevation_m", 3400.0)),
                "candlestick_ratio": float(raw.get("candlestick_ratio", 0.1)),
                "delamination_risk": float(raw.get("delamination_risk", 0.1)),
            },
        )

    def _fit_welford_on_dicts(self, pitches: Sequence[dict[str, Any]]) -> WelfordFeatureSnapshot:
        records = [self._to_feature_record(p) for p in pitches]
        return self.welford_norm.fit(records)

    def _build_safety_inputs(
        self,
        ctx: ClimberContext,
        raw_pitches: Sequence[dict[str, Any]],
        snapshot: WelfordFeatureSnapshot,
        verdicts: dict[str, Any] | None = None,
    ) -> tuple[list[PitchSafetyInput], list[PitchEligibilityDecision], list[dict[str, Any]]]:
        safety_inputs: list[PitchSafetyInput] = []
        rejected: list[PitchEligibilityDecision] = []
        governance_rows: list[dict[str, Any]] = []
        verdicts = verdicts or {}

        for raw in raw_pitches:
            pitch_id = str(raw["pitch_id"])
            spec = IcePitchSpec(
                pitch_id=pitch_id,
                wi_grade=str(raw.get("wi_grade", "WI4")),
                ice_style=str(raw.get("ice_style", "PURE_ICE")),
                elevation_m=float(raw.get("elevation_m", 3400.0)),
                slope_bucket=str(raw.get("slope_bucket", "STEEP_60_75")),
                ice_condition=str(raw.get("ice_condition", "SOLID_BLUE")),
            )
            elig = self.ctx_prep.evaluate_pitch_eligibility(ctx, spec)
            if not elig.eligible:
                rejected.append(elig)

            verdict = verdicts.get(pitch_id)
            gov_blocked, gov_reason, gov_source = self.report_recall.gate_pitch(raw, verdict)
            governance_rows.append(
                {
                    "pitch_id": pitch_id,
                    "blocked": bool(gov_blocked),
                    "reason_code": gov_reason,
                    "source": gov_source,
                    "adjudication_decision": getattr(verdict, "decision", "UNTRACKED"),
                    "usable_reading_ids": list(getattr(verdict, "usable_reading_ids", ())),
                    "revoked_reading_ids": list(getattr(verdict, "revoked_reading_ids", ())),
                    "independent_source_ids": list(getattr(verdict, "independent_source_ids", ())),
                }
            )

            norm = self.welford_norm.transform_one(self._to_feature_record(raw), frozen=snapshot)
            windows = tuple(dict(w) for w in raw.get("solar_melt_windows", []))
            safety_inputs.append(
                PitchSafetyInput(
                    pitch_id=spec.pitch_id,
                    wi_grade=spec.wi_grade,
                    ice_style=spec.ice_style,
                    slope_bucket=spec.slope_bucket,
                    ice_condition=spec.ice_condition,
                    aspect=str(raw.get("aspect", "N")).upper(),
                    ice_age_hours=float(raw.get("ice_age_hours", 12.0)),
                    candlestick_ratio=float(raw.get("candlestick_ratio", 0.1)),
                    delamination_risk=float(raw.get("delamination_risk", 0.1)),
                    solar_melt_windows=windows,
                    normalized_features=norm,
                    eligibility=elig,
                    # Governance/eligibility masks isolate tainted or faulty
                    # candidates from the batch softmax so they cannot perturb
                    # the safety probabilities of the other pitches.
                    valid=bool(elig.eligible and not gov_blocked),
                )
            )
        return safety_inputs, rejected, governance_rows

    def _welford_fit_pitches(
        self,
        raw_pitches: Sequence[dict[str, Any]],
        verdicts: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Keep contaminated/faulty records out of the normalization baseline.

        The frozen seed baseline is used by default; when a custom batch is fit
        on the fly, records already quarantined by report governance or an
        explicit fault marker must not shift the Welford statistics of the
        healthy pitches.
        """
        clean: list[dict[str, Any]] = []
        for raw in raw_pitches:
            pitch_id = str(raw["pitch_id"])
            verdict = verdicts.get(pitch_id)
            blocked, _, _ = self.report_recall.gate_pitch(raw, verdict)
            if not blocked:
                clean.append(raw)
        return clean or list(raw_pitches)

    def rank_pitches(
        self,
        guide_request: dict[str, Any],
        candidates: Sequence[dict[str, Any]] | None = None,
        top_k_override: int | None = None,
        fit_custom_baseline: bool = False,
        reports: Sequence[dict[str, Any]] | None = None,
        withdrawals: Sequence[dict[str, Any]] | None = None,
        late_records: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Apply an optional ordered report scenario (submit -> withdraw -> late
        # records) through the durable governance ledger before ranking.
        report_scenario: dict[str, Any] | None = None
        if reports or withdrawals or late_records:
            report_scenario = self.report_recall.apply_scenario(
                {
                    "reports": list(reports or []),
                    "withdrawals": list(withdrawals or []),
                    "late_records": list(late_records or []),
                }
            )

        # Pin ONE policy snapshot for the whole request: safety ranking and
        # melt reranking must both judge with this exact version even if a
        # concurrent publish/rollback swaps the active version mid-run.
        active = self.policy_vault.get_active_policy()
        policy = active.policy
        raw_pitches = list(candidates) if candidates is not None else list(self.seed_pitches)
        if not raw_pitches:
            raise ValueError("Candidate pitch list cannot be empty")

        req_top_k = top_k_override if top_k_override is not None else int(guide_request.get("top_k", policy.top_k))
        ctx_in = ClimberContextInput(
            guide_id=str(guide_request.get("guide_id", "GUIDE-ANON")),
            max_wi_grade=guide_request["max_wi_grade"],
            style_preference=str(guide_request.get("style_preference", "PURE_ICE")),
            freezing_level_m=float(guide_request["freezing_level_m"]),
            climb_time_utc=str(guide_request["climb_time_utc"]),
            top_k=req_top_k,
            allow_over_grade_steps=int(
                guide_request.get("allow_over_grade_steps", policy.allow_over_grade_steps)
            ),
            freezing_margin_m=float(
                guide_request.get("freezing_margin_m", policy.freezing_margin_m)
            ),
        )
        ctx = self.ctx_prep.prepare_context(ctx_in)

        pitch_ids = [str(raw["pitch_id"]) for raw in raw_pitches]
        adjudication = self.report_recall.adjudicate(pitch_ids)
        verdicts = {v.pitch_id: v for v in adjudication.verdicts}

        if fit_custom_baseline or self.baseline_snapshot is None:
            fit_pitches = self._welford_fit_pitches(raw_pitches, verdicts)
            snapshot = self._fit_welford_on_dicts(fit_pitches)
        else:
            snapshot = self.baseline_snapshot

        safety_inputs, rejected_elig, governance_rows = self._build_safety_inputs(
            ctx, raw_pitches, snapshot, verdicts
        )
        safety_res = self.safety_ranker.rank_queue(
            ctx,
            safety_inputs,
            config_hash=active.config_hash,
            temperature=policy.temperature,
        )

        div_policy = DiversityPolicySpec(
            top_k=ctx.top_k,
            window_size=policy.window_size,
            max_per_bucket_in_window=policy.max_per_bucket_in_window,
            max_consecutive_same_grade=policy.max_consecutive_same_grade,
            slope_bucket_weights=policy.slope_bucket_weights,
            condition_bucket_weights=policy.condition_bucket_weights,
        )
        div_res = self.div_mix.diversify(safety_res.ranked_items, policy=div_policy)
        pinned_melt_policy = self.policy_vault.build_melt_policy(policy)
        melt_res = self.melt_rerank.rerank(
            div_res.scattered_items,
            climb_time_utc=ctx.climb_time_utc,
            config_hash=active.config_hash,
            policy=pinned_melt_policy,
        )

        top_ids = [p.pitch_id for p in melt_res.surviving_pitches]
        excluded_ids = [e.pitch_id for e in melt_res.excluded_pitches]
        governance_blocked_ids = [row["pitch_id"] for row in governance_rows if row["blocked"]]
        pin_consistent = (
            safety_res.config_hash == active.config_hash
            and melt_res.config_hash == active.config_hash
        )
        journal_entry = self.rank_log.append_decision(
            guide_id=ctx.guide_id,
            policy_version=active.version,
            config_hash=active.config_hash,
            top_pitch_ids=top_ids,
            excluded_pitch_ids=excluded_ids,
            metadata={
                "status_code": melt_res.status_code,
                "conserved_count": div_res.conserved_count,
                "rejected_eligibility": len(rejected_elig),
                "version_pin_consistent": pin_consistent,
                "governance_blocked_pitch_ids": governance_blocked_ids,
                "report_adjudication_summary": adjudication.summary(),
            },
        )
        return {
            "policy_version": active.version,
            "config_hash": active.config_hash,
            "version_pin": {
                "policy_version": active.version,
                "config_hash": active.config_hash,
                "safety_config_hash": safety_res.config_hash,
                "melt_config_hash": melt_res.config_hash,
                "consistent": pin_consistent,
            },
            "degraded": active.degraded,
            "fallback_reason": active.fallback_reason,
            "guide_context": ctx.to_dict(),
            "welford_zero_variance_features": list(snapshot.zero_variance_features),
            "eligibility_rejected": [r.to_dict() for r in rejected_elig],
            "report_governance": adjudication.to_dict(),
            "governance_decisions": governance_rows,
            **({"report_scenario": report_scenario} if report_scenario is not None else {}),
            "safety_ranking": safety_res.to_dict(),
            "diversity_scatter": div_res.to_dict(),
            "melt_rerank": melt_res.to_dict(),
            "final_schedule": [p.to_dict() for p in melt_res.surviving_pitches],
            "journal_entry": journal_entry.to_dict(),
        }

    def run_demo(self) -> dict[str, Any]:
        req_file = self.sample_dir / "guide_climb_requests.json"
        requests_data = self._load_json_optional(req_file) or {"requests": []}
        valid_results: list[dict[str, Any]] = []
        rejected_requests: list[dict[str, Any]] = []

        for req in requests_data.get("requests", []):
            try:
                valid_results.append(self.rank_pitches(req))
            except Exception as exc:
                rejected_requests.append(
                    {
                        "guide_id": req.get("guide_id"),
                        "error_code": getattr(exc, "code", type(exc).__name__),
                        "error": str(exc),
                    }
                )
        return {
            "mode": "demo",
            "active_policy": self.policy_vault.get_active_policy().to_dict(),
            "ranked_runs": valid_results,
            "rejected_requests": rejected_requests,
            "journal_verification": self.rank_log.verify_chain().to_dict(),
        }

    def run_degraded_scenarios(self) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="ice_climb_degraded_") as tmp_dir:
            blocker_file = Path(tmp_dir) / "blocker_file"
            blocker_file.write_text("regular file blocking sqlite directory", encoding="utf-8")
            blocked_db = blocker_file / "nested.sqlite"
            degraded_pipe = IceClimbPipeline(
                vault_db_path=blocked_db,
                config_dir=self.config_dir,
                sample_dir=self.sample_dir,
            )
            dirty_data = self._load_json_optional(self.sample_dir / "icefall_candidates_dirty.json") or {}
            dirty_pitches = list(dirty_data.get("telemetry_offset_batch", []))
            dirty_req = {
                "guide_id": "GUIDE-DEGRADED-PROBE",
                "max_wi_grade": "WI5",
                "style_preference": "ALPINE_ANY",
                "freezing_level_m": 4000.0,
                "climb_time_utc": "2026-01-18T06:30:00Z",
                "top_k": 4,
            }
            dirty_rank = degraded_pipe.rank_pitches(
                dirty_req, candidates=dirty_pitches, fit_custom_baseline=True
            )
            export_res = degraded_pipe.rank_log.export_snapshot(blocker_file / "nested_journal.json")
            eval_summary = degraded_pipe.run_eval()
            return {
                "mode": "degraded",
                "store_status": {
                    "degraded": degraded_pipe.store.status.degraded,
                    "fallback_reason": degraded_pipe.store.status.fallback_reason,
                    "journal_mode": degraded_pipe.store.status.journal_mode,
                },
                "dirty_telemetry_run": {
                    "zero_variance_features": dirty_rank["welford_zero_variance_features"],
                    "excluded_melt_count": len(dirty_rank["melt_rerank"]["excluded_pitches"]),
                    "surviving_count": len(dirty_rank["final_schedule"]),
                    "final_schedule": dirty_rank["final_schedule"],
                },
                "blocked_export_result": export_res.to_dict(),
                "eval_degenerate_slices": eval_summary.to_dict(),
            }

    def run_eval(
        self, eval_payload: dict[str, Any] | None = None, k_override: int | None = None
    ) -> EvalAggregateSummary:
        data = eval_payload
        if data is None:
            data = self._load_json_optional(self.sample_dir / "ice_eval_queries.json") or {
                "k": 4,
                "queries": [],
            }
        k = k_override if k_override is not None else int(data.get("k", 4))
        return self.ndcg_eval.evaluate_suite(data.get("queries", []), k=k)

    def get_active_policy(self) -> PolicyVersionSnapshot:
        return self.policy_vault.get_active_policy()

    def publish_policy(
        self, payload: dict[str, Any], expected_version: int, published_by: str, reason: str
    ) -> PolicyPublishReceipt:
        return self.policy_vault.publish_policy(
            new_policy=payload,
            expected_version=expected_version,
            published_by=published_by,
            reason=reason,
        )

    def rollback_policy(
        self, target_version: int, expected_version: int, published_by: str, reason: str
    ) -> PolicyPublishReceipt:
        return self.policy_vault.rollback_to_version(
            target_version=target_version,
            expected_version=expected_version,
            published_by=published_by,
            reason=reason,
        )

    def verify_journal(self) -> ChainVerificationReport:
        return self.rank_log.verify_chain()

    def close(self) -> None:
        self.store.close()
