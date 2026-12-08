import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from ice_climb_rank import IceClimbPipeline
from ice_climb_rank.cli import run_cli
from ice_climb_rank.crag_wal_store import CragWalStore
from ice_climb_rank.ice_report_recall import (
    ERR_LATE_RECORD_AFTER_WITHDRAWAL,
    ERR_REPORT_DUPLICATE,
    IceReportRecallError,
    IceReportRecallService,
)
from ice_climb_rank.server import create_server

ROOT = Path(__file__).resolve().parents[1]
SCENARIO_FILE = ROOT / "sample_data" / "report_recall_scenario.json"


def guide_request(**overrides):
    req = {
        "guide_id": "GUIDE-RECALL-TEST",
        "max_wi_grade": "WI6",
        "style_preference": "ALPINE_ANY",
        "freezing_level_m": 3700.0,
        "climb_time_utc": "2026-01-18T03:00:00Z",
        "top_k": 6,
    }
    req.update(overrides)
    return req


def pitch(pitch_id, *, grade="WI4", style="PURE_ICE", bucket="STEEP_60_75",
          condition="SOLID_BLUE", aspect="N", elev=3500.0, thick=52.0, temp=-9.0,
          slope=68.0, candle=0.1, delam=0.08, age=12.0, windows=None, **extra):
    row = {
        "pitch_id": pitch_id,
        "wi_grade": grade,
        "ice_style": style,
        "slope_bucket": bucket,
        "ice_condition": condition,
        "aspect": aspect,
        "ice_thickness_cm": thick,
        "ice_surface_temp_c": temp,
        "slope_angle_deg": slope,
        "elevation_m": elev,
        "candlestick_ratio": candle,
        "delamination_risk": delam,
        "ice_age_hours": age,
        "solar_melt_windows": windows or [],
    }
    row.update(extra)
    return row


def contaminated_report():
    return {
        "report_id": "RPT-BAD-01",
        "author": "STATION-07",
        "source": "auto-station-07",
        "submitted_at_utc": "2026-01-18T04:30:00Z",
        "readings": [
            {
                "reading_id": "RD-BAD-MIX",
                "pitch_id": "P-MIXED-STEEP",
                "source_id": "STATION-07",
                "received_at_utc": "2026-01-18T04:31:00Z",
                "safety_prob": 0.91,
            },
            {
                "reading_id": "RD-BAD-ONLY",
                "pitch_id": "P-ONLY-CONTAM",
                "source_id": "STATION-07",
                "received_at_utc": "2026-01-18T04:31:05Z",
                "safety_prob": 0.88,
            },
        ],
    }


def independent_report():
    return {
        "report_id": "RPT-INDEP-02",
        "author": "GUIDE-CHEN",
        "source": "manual-independent",
        "submitted_at_utc": "2026-01-18T05:10:00Z",
        "readings": [
            {
                "reading_id": "RD-INDEP-MIX",
                "pitch_id": "P-MIXED-STEEP",
                "source_id": "GUIDE-CHEN-MANUAL",
                "received_at_utc": "2026-01-18T05:12:00Z",
                "quality": "OK",
                "safety_prob": 0.86,
            }
        ],
    }


class TestIceReportRecallService(unittest.TestCase):
    def setUp(self):
        self.registry = IceReportRecallService(CragWalStore(":memory:"))

    def test_withdrawal_adjudicates_independent_reading_for_mixed_steep_wall(self):
        self.registry.submit_report(contaminated_report())
        self.registry.submit_report(independent_report())

        receipt = self.registry.withdraw_report(
            "RPT-BAD-01", withdrawn_by="CHIEF", reason="contaminated_scores"
        )

        self.assertEqual(receipt.action, "WITHDRAW")
        self.assertEqual(
            set(receipt.affected_pitch_ids), {"P-MIXED-STEEP", "P-ONLY-CONTAM"}
        )
        self.assertIn("RD-BAD-ONLY", receipt.revoked_reading_ids)
        # The mixed steep wall keeps its independent reading and is NOT stopped.
        self.assertEqual(receipt.still_usable_pitch_ids, ("P-MIXED-STEEP",))

        adj = self.registry.adjudicate(["P-MIXED-STEEP", "P-ONLY-CONTAM"])
        by_id = {v.pitch_id: v for v in adj.verdicts}

        mixed = by_id["P-MIXED-STEEP"]
        self.assertEqual(mixed.decision, "RANKABLE")
        self.assertTrue(mixed.rankable)
        self.assertEqual(mixed.usable_reading_ids, ("RD-INDEP-MIX",))
        self.assertEqual(mixed.revoked_reading_ids, ("RD-BAD-MIX",))
        self.assertIn("GUIDE-CHEN-MANUAL", mixed.independent_source_ids)

        only = by_id["P-ONLY-CONTAM"]
        self.assertEqual(only.decision, "REVOKED")
        self.assertFalse(only.rankable)
        self.assertEqual(only.reason_code, "ALL_OLD_SCORES_REVOKED_BY_REPORT_WITHDRAWAL")
        self.assertEqual(only.revoked_reading_ids, ("RD-BAD-ONLY",))

        self.assertEqual(adj.summary()["revoked"], 1)
        self.assertEqual(adj.summary()["rankable"], 1)
        self.assertEqual(self.registry.stats()["tombstones"], 2)

    def test_late_old_records_after_withdrawal_are_rejected_forever(self):
        self.registry.submit_report(contaminated_report())
        self.registry.submit_report(independent_report())
        self.registry.withdraw_report("RPT-BAD-01")

        late_only = {
            "reading_id": "RD-LATE-ONLY",
            "report_id": "RPT-BAD-01",
            "pitch_id": "P-ONLY-CONTAM",
            "received_at_utc": "2026-01-18T07:15:00Z",
            "safety_prob": 0.99,
        }
        receipt = self.registry.ingest_reading(late_only)
        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.reason_code, ERR_LATE_RECORD_AFTER_WITHDRAWAL)

        late_mix = dict(late_only, reading_id="RD-LATE-MIX", pitch_id="P-MIXED-STEEP",
                        received_at_utc="2026-01-18T07:20:00Z")
        receipt_mix = self.registry.ingest_reading(late_mix)
        self.assertFalse(receipt_mix.accepted)
        self.assertEqual(receipt_mix.reason_code, ERR_LATE_RECORD_AFTER_WITHDRAWAL)

        # Strict mode raises instead of returning a receipt.
        with self.assertRaises(IceReportRecallError) as ctx:
            self.registry.ingest_reading(dict(late_only, reading_id="RD-LATE-2"), strict=True)
        self.assertEqual(ctx.exception.code, ERR_LATE_RECORD_AFTER_WITHDRAWAL)

        rejected = self.registry.list_rejected_records()
        self.assertEqual({r["reading_id"] for r in rejected},
                         {"RD-LATE-ONLY", "RD-LATE-MIX", "RD-LATE-2"})
        # No late reading ever entered the ledger.
        report = self.registry.get_report("RPT-BAD-01")
        self.assertEqual({r.reading_id for r in report.readings},
                         {"RD-BAD-MIX", "RD-BAD-ONLY"})

        adj = self.registry.adjudicate(["P-ONLY-CONTAM", "P-MIXED-STEEP"])
        by_id = {v.pitch_id: v for v in adj.verdicts}
        self.assertEqual(by_id["P-ONLY-CONTAM"].decision, "REVOKED")
        self.assertEqual(by_id["P-MIXED-STEEP"].decision, "RANKABLE")

    def test_faulty_reading_in_active_report_is_quarantined(self):
        self.registry.submit_report({
            "report_id": "RPT-FAULT-03",
            "submitted_at_utc": "2026-01-18T04:00:00Z",
            "readings": [
                {"reading_id": "RD-FAULT-X", "pitch_id": "P-FAULT",
                 "quality": "FAULTY", "faulty": True},
                {"reading_id": "RD-GOOD-Y", "pitch_id": "P-GOOD"},
            ],
        })
        adj = self.registry.adjudicate(["P-FAULT", "P-GOOD"])
        by_id = {v.pitch_id: v for v in adj.verdicts}
        self.assertEqual(by_id["P-FAULT"].decision, "QUARANTINED")
        self.assertEqual(by_id["P-FAULT"].reason_code, "FAULTY_READING_QUARANTINED")
        self.assertEqual(by_id["P-GOOD"].decision, "RANKABLE")

    def test_duplicate_and_unknown_report_handling(self):
        report = contaminated_report()
        self.registry.submit_report(report)
        with self.assertRaises(IceReportRecallError) as ctx:
            self.registry.submit_report(report)
        self.assertEqual(ctx.exception.code, ERR_REPORT_DUPLICATE)

        skipped = self.registry.submit_report(report, on_duplicate="skip")
        self.assertEqual(skipped.report_id, "RPT-BAD-01")

        with self.assertRaises(IceReportRecallError):
            self.registry.withdraw_report("RPT-NOPE")

    def test_tombstones_and_rejections_persist_in_file_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "report_vault.sqlite")
            store1 = CragWalStore(db)
            svc1 = IceReportRecallService(store=store1)
            svc1.submit_report(contaminated_report())
            svc1.withdraw_report("RPT-BAD-01")
            store1.close()

            store2 = CragWalStore(db)
            try:
                svc2 = IceReportRecallService(store=store2)
                adj = svc2.adjudicate(["P-ONLY-CONTAM"])
                self.assertEqual(adj.verdicts[0].decision, "REVOKED")
                receipt = svc2.ingest_reading({
                    "reading_id": "RD-AFTER-REOPEN",
                    "report_id": "RPT-BAD-01",
                    "pitch_id": "P-ONLY-CONTAM",
                    "received_at_utc": "2026-01-18T08:00:00Z",
                })
                self.assertFalse(receipt.accepted)
                self.assertEqual(receipt.reason_code, ERR_LATE_RECORD_AFTER_WITHDRAWAL)
                self.assertEqual(len(svc2.list_tombstones(report_id="RPT-BAD-01")), 2)
            finally:
                store2.close()


class TestPipelineReportGovernance(unittest.TestCase):
    def _candidates(self):
        return [
            pitch("P-MIXED-STEEP", grade="WI5", style="MIXED_ROCK_ICE",
                  bucket="OVERHANG_MIXED_85P", condition="MIXED_DRY", elev=3680,
                  thick=41.0, temp=-10.4, slope=88.0, candle=0.14, delam=0.11, age=18.0),
            pitch("P-ONLY-CONTAM", grade="WI4", bucket="STEEP_60_75", elev=3520,
                  thick=52.0, temp=-9.0, slope=69.0),
            pitch("P-PLAIN-GENTLE", grade="WI3", bucket="GENTLE_45_60",
                  condition="BRITTLE_COLD", aspect="NW", elev=3340, thick=49.0,
                  temp=-14.8, slope=54.0, candle=0.05, delam=0.04, age=22.0),
        ]

    def test_existing_rank_entry_keeps_independent_mixed_wall_and_blocks_revoked(self):
        pipe = IceClimbPipeline()
        try:
            result = pipe.rank_pitches(
                guide_request(),
                candidates=self._candidates(),
                fit_custom_baseline=True,
                reports=[contaminated_report(), independent_report()],
                withdrawals=[{"report_id": "RPT-BAD-01",
                              "reason": "station_calibration_fault",
                              "withdrawn_by": "CHIEF"}],
                late_records=[{
                    "reading_id": "RD-LATE-ONLY",
                    "report_id": "RPT-BAD-01",
                    "pitch_id": "P-ONLY-CONTAM",
                    "received_at_utc": "2026-01-18T07:15:00Z",
                }],
            )

            final_ids = [p["pitch_id"] for p in result["final_schedule"]]
            ranked_ids = [p["pitch_id"] for p in result["safety_ranking"]["ranked_items"]]
            self.assertIn("P-MIXED-STEEP", final_ids)
            self.assertIn("P-PLAIN-GENTLE", final_ids)
            self.assertNotIn("P-ONLY-CONTAM", final_ids)
            self.assertNotIn("P-ONLY-CONTAM", ranked_ids)
            self.assertIn("P-MIXED-STEEP", ranked_ids)

            decisions = {g["pitch_id"]: g for g in result["governance_decisions"]}
            self.assertTrue(decisions["P-ONLY-CONTAM"]["blocked"])
            self.assertEqual(
                decisions["P-ONLY-CONTAM"]["reason_code"],
                "ALL_OLD_SCORES_REVOKED_BY_REPORT_WITHDRAWAL",
            )
            self.assertFalse(decisions["P-MIXED-STEEP"]["blocked"])
            self.assertEqual(decisions["P-MIXED-STEEP"]["adjudication_decision"], "RANKABLE")
            self.assertIn("RD-INDEP-MIX", decisions["P-MIXED-STEEP"]["usable_reading_ids"])

            late = result["report_scenario"]["late_record_ingests"]
            self.assertEqual(late[0]["reason_code"], ERR_LATE_RECORD_AFTER_WITHDRAWAL)
            self.assertFalse(late[0]["accepted"])

            pin = result["version_pin"]
            self.assertTrue(pin["consistent"])
            self.assertEqual(pin["safety_config_hash"], result["config_hash"])
            self.assertEqual(pin["melt_config_hash"], result["config_hash"])
        finally:
            pipe.close()

    def test_policy_publish_and_rollback_cannot_resurrect_revoked_pitch(self):
        pipe = IceClimbPipeline()
        try:
            pipe.rank_pitches(
                guide_request(),
                candidates=self._candidates(),
                fit_custom_baseline=True,
                reports=[contaminated_report(), independent_report()],
                withdrawals=[{"report_id": "RPT-BAD-01", "reason": "recall"}],
            )

            v1 = pipe.get_active_policy()
            v1_hash = v1.config_hash
            policy_doc = v1.policy.to_canonical_dict()
            policy_doc["top_k"] = 3
            receipt_pub = pipe.publish_policy(policy_doc, expected_version=1,
                                              published_by="tester", reason="tighten-topk")
            self.assertEqual(receipt_pub.version, 2)

            receipt_rb = pipe.rollback_policy(
                target_version=1, expected_version=2,
                published_by="tester", reason="rollback",
            )
            self.assertEqual(receipt_rb.action, "ROLLBACK")
            self.assertEqual(receipt_rb.config_hash, v1_hash)

            # Ranking after rollback still honors the independent withdrawal tombstone.
            result = pipe.rank_pitches(
                guide_request(top_k=6), candidates=self._candidates(), fit_custom_baseline=True
            )
            final_ids = [p["pitch_id"] for p in result["final_schedule"]]
            self.assertNotIn("P-ONLY-CONTAM", final_ids)
            self.assertIn("P-MIXED-STEEP", final_ids)
            self.assertEqual(result["config_hash"], v1_hash)
            self.assertTrue(result["version_pin"]["consistent"])
            self.assertEqual(result["report_governance"]["summary"]["revoked"], 1)
            self.assertGreaterEqual(len(pipe.report_recall.list_tombstones()), 2)
        finally:
            pipe.close()

    def test_faulty_reading_mixed_in_batch_does_not_change_other_probabilities(self):
        clean = [
            pitch("P-A", thick=55.0, temp=-10.0, slope=67.0, candle=0.08, delam=0.05),
            pitch("P-B", grade="WI5", bucket="VERTICAL_75_85", thick=64.0, temp=-11.2,
                  slope=82.0, candle=0.12, delam=0.09),
            pitch("P-C", bucket="GENTLE_45_60", condition="BRITTLE_COLD", aspect="NW",
                  thick=49.0, temp=-14.8, slope=54.0, candle=0.05, delam=0.04),
        ]
        faulty = pitch(
            "P-FAULT-BATCH", thick=1000000.0, temp=120.0, slope=67.0,
            candle=0.95, delam=0.99, faulty_reading=True, reading_quality="FAULTY",
        )

        pipe = IceClimbPipeline()
        try:
            base = pipe.rank_pitches(guide_request(), candidates=clean, fit_custom_baseline=True)
            contaminated = pipe.rank_pitches(
                guide_request(), candidates=clean + [faulty], fit_custom_baseline=True
            )

            base_probs = {i["pitch_id"]: i["safety_prob"]
                          for i in base["safety_ranking"]["ranked_items"]}
            dirty_probs = {i["pitch_id"]: i["safety_prob"]
                           for i in contaminated["safety_ranking"]["ranked_items"]}
            base_logits = {i["pitch_id"]: i["raw_logit"]
                           for i in base["safety_ranking"]["ranked_items"]}
            dirty_logits = {i["pitch_id"]: i["raw_logit"]
                            for i in contaminated["safety_ranking"]["ranked_items"]}

            self.assertNotIn("P-FAULT-BATCH", dirty_probs)
            for pid in base_probs:
                self.assertIn(pid, dirty_probs)
                self.assertAlmostEqual(base_probs[pid], dirty_probs[pid], places=12,
                                       msg=f"safety_prob changed for {pid} after fault mixing")
                self.assertAlmostEqual(base_logits[pid], dirty_logits[pid], places=12)

            base_order = [p["pitch_id"] for p in base["final_schedule"]]
            dirty_order = [p["pitch_id"] for p in contaminated["final_schedule"]]
            self.assertEqual(base_order, dirty_order)
            for a, b in zip(base["final_schedule"], contaminated["final_schedule"]):
                self.assertAlmostEqual(a["final_score"], b["final_score"], places=10)

            fault_decision = next(
                g for g in contaminated["governance_decisions"]
                if g["pitch_id"] == "P-FAULT-BATCH"
            )
            self.assertTrue(fault_decision["blocked"])
            self.assertEqual(fault_decision["reason_code"], "FAULTY_READING_QUARANTINED")
        finally:
            pipe.close()

    def test_report_flagged_faulty_reading_also_preserves_batch_probabilities(self):
        clean = [
            pitch("P-A", thick=55.0, temp=-10.0, slope=67.0),
            pitch("P-B", grade="WI5", bucket="VERTICAL_75_85", thick=64.0, temp=-11.2,
                  slope=82.0),
            pitch("P-C", bucket="GENTLE_45_60", aspect="NW", thick=49.0, temp=-14.8, slope=54.0),
        ]
        extra = pitch("P-FAULT-REPORT", thick=50.0, temp=-8.0, slope=70.0)
        fault_report = {
            "report_id": "RPT-FAULT-BATCH",
            "submitted_at_utc": "2026-01-18T04:00:00Z",
            "readings": [
                {"reading_id": "RD-FAULT-REPORT", "pitch_id": "P-FAULT-REPORT",
                 "quality": "FAULTY", "faulty": True},
            ],
        }
        pipe = IceClimbPipeline()
        try:
            base = pipe.rank_pitches(guide_request(), candidates=clean, fit_custom_baseline=True)
            dirty = pipe.rank_pitches(
                guide_request(), candidates=clean + [extra], fit_custom_baseline=True,
                reports=[fault_report],
            )
            base_probs = {i["pitch_id"]: i["safety_prob"]
                          for i in base["safety_ranking"]["ranked_items"]}
            dirty_probs = {i["pitch_id"]: i["safety_prob"]
                           for i in dirty["safety_ranking"]["ranked_items"]}
            for pid, prob in base_probs.items():
                self.assertAlmostEqual(prob, dirty_probs[pid], places=12)
            self.assertNotIn("P-FAULT-REPORT", dirty_probs)
        finally:
            pipe.close()

    def test_concurrent_policy_switch_keeps_safety_and_melt_on_same_version(self):
        candidates = self._candidates()
        pipe = IceClimbPipeline()
        errors: list[Exception] = []
        stop = threading.Event()

        def rank_worker() -> None:
            try:
                while not stop.is_set():
                    result = pipe.rank_pitches(
                        guide_request(), candidates=candidates, fit_custom_baseline=True
                    )
                    pin = result["version_pin"]
                    if not pin["consistent"]:
                        errors.append(AssertionError(f"pin inconsistent: {pin}"))
                        return
                    if pin["safety_config_hash"] != result["config_hash"] or \
                       pin["melt_config_hash"] != result["config_hash"]:
                        errors.append(AssertionError("stage hashes diverged from pinned snapshot"))
                        return
            except Exception as exc:  # pragma: no cover - recorded for assertion
                errors.append(exc)

        def publish_worker() -> None:
            try:
                for _ in range(6):
                    active = pipe.get_active_policy()
                    doc = active.policy.to_canonical_dict()
                    doc["top_k"] = 3 if doc["top_k"] != 3 else 4
                    pipe.publish_policy(doc, expected_version=active.version,
                                        published_by="concurrent-publisher", reason="swap")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        rank_threads = [threading.Thread(target=rank_worker, daemon=True) for _ in range(6)]
        publisher = threading.Thread(target=publish_worker, daemon=True)
        for t in rank_threads:
            t.start()
        publisher.start()
        publisher.join(timeout=15)
        stop.set()
        for t in rank_threads:
            t.join(timeout=15)
        pipe.close()
        self.assertFalse(errors, msg=[repr(e) for e in errors])


class TestCliAndHttpReportFlow(unittest.TestCase):
    def test_cli_scenario_file_outputs_guide_list_and_persists_governance(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_report.sqlite")
            code, out = run_cli(
                ["--db", db, "rerank", "--input", str(SCENARIO_FILE)]
            )
            self.assertEqual(code, 0, msg=json.dumps(out, ensure_ascii=False)[:2000])

            expected = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))["expected_outcome"]
            final_ids = [p["pitch_id"] for p in out["final_schedule"]]
            for must in expected["final_schedule_must_include"]:
                self.assertIn(must, final_ids)
            for banned in expected["safety_ranking_must_exclude"]:
                self.assertNotIn(banned, [i["pitch_id"] for i in out["safety_ranking"]["ranked_items"]])
            for ingest in out["report_scenario"]["late_record_ingests"]:
                self.assertFalse(ingest["accepted"])
                self.assertEqual(ingest["reason_code"], expected["late_record_reason_code"])
            self.assertTrue(out["version_pin"]["consistent"])

            # A fresh CLI process against the same DB still sees the tombstones.
            code_list, listed = run_cli(["--db", db, "report", "list"])
            self.assertEqual(code_list, 0, msg=listed)
            self.assertEqual(listed["stats"]["withdrawn_reports"], 1)
            self.assertEqual(listed["stats"]["rejected_records"], 2)
            tombstone_pitches = {t["pitch_id"] for t in listed["tombstones"]
                                 if t["report_id"] == "RPT-CONTAM-ST07-20260118"}
            self.assertIn("SQG-ONLY-CONTAM", tombstone_pitches)

            code_adj, adj_out = run_cli([
                "--db", db, "report", "adjudicate",
                "--pitch-ids", "SQG-ONLY-CONTAM,SQG-MIXED-FANG",
            ])
            self.assertEqual(code_adj, 0)
            by_id = {v["pitch_id"]: v for v in adj_out["adjudication"]["verdicts"]}
            self.assertEqual(by_id["SQG-ONLY-CONTAM"]["decision"], "REVOKED")
            self.assertEqual(by_id["SQG-MIXED-FANG"]["decision"], "RANKABLE")

    def test_http_report_submit_withdraw_and_rank(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "http_report.sqlite")
            srv = create_server(host="127.0.0.1", port=0, db_path=db)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                def post(path, payload):
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                submitted = post("/api/v1/ice-reports", {"report": contaminated_report()})
                self.assertEqual(submitted["submitted_reports"][0]["report_id"], "RPT-BAD-01")
                withdrawn = post("/api/v1/ice-reports/withdraw",
                                 {"report_id": "RPT-BAD-01", "reason": "http_recall"})
                self.assertEqual(withdrawn["receipt"]["action"], "WITHDRAW")
                self.assertEqual(withdrawn["adjudication"]["summary"]["revoked"], 2)

                ranked = post("/api/v1/pitches/rank", {
                    "guide_request": guide_request(),
                    "candidates": [
                        pitch("P-ONLY-CONTAM"),
                        pitch("P-PLAIN-GENTLE", grade="WI3", bucket="GENTLE_45_60",
                              aspect="NW", elev=3340, thick=49.0, temp=-14.8, slope=54.0),
                    ],
                })
                ids = [p["pitch_id"] for p in ranked["final_schedule"]]
                self.assertNotIn("P-ONLY-CONTAM", ids)
                self.assertIn("P-PLAIN-GENTLE", ids)
                self.assertTrue(ranked["version_pin"]["consistent"])

                with urllib.request.urlopen(f"{base}/api/v1/ice-reports", timeout=5) as resp:
                    listing = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(listing["stats"]["withdrawn_reports"], 1)
            finally:
                srv.shutdown()
                srv.pipeline.close()
                srv.server_close()


class TestPipelineFacadeAndPayloadAliases(unittest.TestCase):
    def test_scenario_payload_aliases_and_string_withdrawals(self):
        payload = {
            "ice_reports": [contaminated_report()],
            "recalls": ["RPT-BAD-01"],
            "late_readings": [{
                "reading_id": "RD-LATE-ALIAS",
                "report_id": "RPT-BAD-01",
                "pitch_id": "P-ONLY-CONTAM",
                "received_at_utc": "2026-01-18T09:00:00Z",
            }],
        }
        kwargs = IceClimbPipeline.scenario_kwargs_from_payload(payload)
        self.assertEqual(set(kwargs), {"reports", "withdrawals", "late_records"})
        self.assertEqual(kwargs["withdrawals"], ["RPT-BAD-01"])

        pipe = IceClimbPipeline()
        try:
            applied = pipe.report_recall.apply_scenario({
                "reports": kwargs["reports"],
                "withdrawals": kwargs["withdrawals"],
                "late_records": kwargs["late_records"],
            })
            self.assertEqual(applied["withdrawals"][0]["action"], "WITHDRAW")
            self.assertFalse(applied["late_record_ingests"][0]["accepted"])
            # Pipeline facades delegate to the same ledger.
            verdict = pipe.adjudicate_report_scores(["P-ONLY-CONTAM"])
            self.assertEqual(verdict.verdicts[0].decision, "REVOKED")
            with self.assertRaises(IceReportRecallError):
                pipe.withdraw_ice_report("RPT-DOES-NOT-EXIST")
            submitted = pipe.submit_ice_report(independent_report(), on_duplicate="skip")
            self.assertEqual(submitted.report_id, "RPT-INDEP-02")
            # Attribute aliases all point at the same service.
            self.assertIs(pipe.report_vault, pipe.report_recall)
            self.assertIs(pipe.report_registry, pipe.report_recall)
            self.assertIs(pipe.ice_report_recall, pipe.report_recall)
        finally:
            pipe.close()


if __name__ == "__main__":
    unittest.main()
