"""Upgrade Batch 1 (Workstream A / C03) temporal unit & physical lag conversion tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import run_pipeline as rp  # noqa: E402
from aleph.auto_causal import (  # noqa: E402
    apply_model,
    convert_lag_duration_to_ticks,
    propose_model,
    review_model,
)
from aleph.validator import validate_workspace  # noqa: E402


def _run_cli(script_name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script_name), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class UpgradeTemporalUnitsTests(unittest.TestCase):
    def test_c03_convert_lag_duration_exact_calendar_and_rounding_policies(self) -> None:
        # Exact calendar ratio conversions (no 30d/365d drift)
        self.assertEqual(convert_lag_duration_to_ticks("P2M", "P1M"), (2, "exact_calendar_ratio"))
        self.assertEqual(convert_lag_duration_to_ticks("P1Y", "P1M"), (12, "exact_calendar_ratio"))
        self.assertEqual(convert_lag_duration_to_ticks("P3M", "P3M"), (1, "exact_calendar_ratio"))
        self.assertEqual(convert_lag_duration_to_ticks("P2W", "P1W"), (2, "exact_calendar_ratio"))
        self.assertEqual(convert_lag_duration_to_ticks("P14D", "P1W"), (2, "exact_calendar_ratio"))
        self.assertEqual(convert_lag_duration_to_ticks("P3D", "P1D"), (3, "exact_calendar_ratio"))

        # Non-exact sub-step rounding policy explicitly documented
        ticks_10d_m, policy_10d_m = convert_lag_duration_to_ticks("P10D", "P1M")
        self.assertEqual(ticks_10d_m, 1)
        self.assertEqual(policy_10d_m, "fixed_seconds_30d_month_365d_year_round_half_up")

        ticks_45d_m, policy_45d_m = convert_lag_duration_to_ticks("P45D", "P1M")
        self.assertEqual(ticks_45d_m, 2)
        self.assertEqual(policy_45d_m, "fixed_seconds_30d_month_365d_year_round_half_up")

        # Legacy timestep=None preserves 1-tick-per-day default
        self.assertEqual(convert_lag_duration_to_ticks("P2M", None), (60, "default_daily_tick_30d_month_365d_year"))
        self.assertEqual(convert_lag_duration_to_ticks("P1Y", None), (365, "default_daily_tick_30d_month_365d_year"))

    def test_c03_end_to_end_physical_lags_daily_weekly_monthly_to_final_trace(self) -> None:
        cases = [
            ("daily", "P1D", "P6D", "with a lag of 3 days", "days", "P3D", 3, 6),
            ("weekly", "P1W", "P42D", "with a lag of 2 weeks", "weeks", "P2W", 2, 6),
            ("monthly", "P1M", "P6M", "with a lag of 2 months", "months", "P2M", 2, 6),
        ]
        for label, timestep, horizon, lag_phrase, expected_unit, expected_dur, expected_lag_ticks, ticks in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    ledger = root / f"{label}.json"
                    ledger.write_text(
                        json.dumps(
                            [
                                {
                                    "claim_id": f"claim:{label}-lag",
                                    "record_type": "claim",
                                    "claim": f"Policy Rate decreases Output Gap via higher borrowing costs {lag_phrase}",
                                    "evidence": (
                                        f"Rate increase lowers output gap by 0.30 {lag_phrase} "
                                        "(2025-12-01, unit %, baseline 4.0)."
                                    ),
                                    "source_factor": "Policy Rate",
                                    "target_factor": "Output Gap",
                                    "sign": -1,
                                    "effect_size": 0.30,
                                    "mechanism": "higher borrowing costs suppressing investment demand",
                                    "observation_time": "2025-12-01",
                                    "node_measurements": {
                                        "factor:policy-rate": {"baseline": 4.0, "time": "2025-12-01", "unit": "%"},
                                        "factor:output-gap": {"baseline": 1.0, "time": "2025-12-01", "unit": "%"},
                                    },
                                    "confidence": "high",
                                }
                            ]
                        ),
                        encoding="utf-8",
                    )
                    ws = root / f"ws-{label}"
                    res = rp.run_pipeline(
                        workspace=ws,
                        ledger=ledger,
                        mode="deterministic",
                        formula_version="2.2.0",
                        seed="42",
                        ticks=ticks,
                        horizon=horizon,
                        timestep=timestep,
                        offline_provisional=True,
                        finalize=False,
                    )
                    self.assertTrue(res["ok"], res)
                    edges = json.loads((ws / "edges.json").read_text(encoding="utf-8"))
                    self.assertEqual(len(edges), 1)
                    edge = edges[0]
                    self.assertEqual(edge["lag_ticks"], expected_lag_ticks)
                    self.assertEqual(edge["lag_unit"], expected_unit)
                    self.assertEqual(edge["lag_duration"], expected_dur)
                    self.assertEqual(edge["lag_conversion_policy"], "exact_calendar_ratio")

                    # Verify actual delivery_tick - emission_tick in final execution-trace.json
                    trace = json.loads((ws / "execution-trace.json").read_text(encoding="utf-8"))
                    steps = trace.get("steps") or []
                    self.assertGreater(len(steps), 0, f"{label}: trace must have active edge deliveries")
                    observed_lags = {int(s["delivery_tick"]) - int(s["emission_tick"]) for s in steps}
                    self.assertEqual(observed_lags, {expected_lag_ticks})

    def test_c03_apply_model_recomputes_physical_lag_against_workspace_timestep(self) -> None:
        # Propose without timestep (legacy default -> 60 daily ticks, preserves lag_duration="P2M"),
        # then apply_model into initialized workspace with timestep="P1M" -> converts to 2 ticks!
        claims = [
            {
                "claim_id": "claim:m2",
                "record_type": "claim",
                "claim": "Policy Rate decreases Output Gap via tighter credit with a lag of 2 months",
                "evidence": "Rate hike lowers output gap by 0.25 with a lag of 2 months (2025-12-01, unit %).",
                "source_factor": "Policy Rate",
                "target_factor": "Output Gap",
                "sign": -1,
                "effect_size": 0.25,
                "mechanism": "tighter credit conditions",
                "observation_time": "2025-12-01",
                "node_measurements": {
                    "factor:policy-rate": {"baseline": 4.0, "time": "2025-12-01", "unit": "%"},
                    "factor:output-gap": {"baseline": 1.0, "time": "2025-12-01", "unit": "%"},
                },
                "confidence": "high",
            }
        ]
        prop_legacy = propose_model(claims)  # timestep=None -> legacy default 60
        edge_prop = prop_legacy["candidate_edges"][0]
        self.assertEqual(edge_prop["lag_ticks"], 60)
        self.assertEqual(edge_prop["lag_duration"], "P2M")
        self.assertEqual(edge_prop["lag_unit"], "months")

        rev = review_model(prop_legacy)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws-p1m"
            proc = _run_cli(
                "init_simulation_workspace.py",
                [
                    "--workspace",
                    str(ws),
                    "--force",
                    "--horizon",
                    "P6M",
                    "--timestep",
                    "P1M",
                    "--offline-provisional",
                    "--offline-reason",
                    "lag conversion test",
                ],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            apply_model(prop_legacy, rev, ws, into_initialized=True)
            cand_edges_path = ws / "candidate-edges.json"
            target_path = cand_edges_path if cand_edges_path.is_file() else (ws / "edges.json")
            applied_edges = json.loads(target_path.read_text(encoding="utf-8"))
            self.assertEqual(applied_edges[0]["lag_ticks"], 2)
            self.assertEqual(applied_edges[0]["lag_duration"], "P2M")
            self.assertEqual(applied_edges[0]["lag_conversion_policy"], "exact_calendar_ratio")

    def test_c03_explicit_ticks_unchanged_across_timesteps_and_legacy_replay_invariant(self) -> None:
        # 1) Explicit ticks stay invariant across P1D, P1W, P1M
        claims = [
            {
                "claim_id": "claim:explicit-ticks",
                "record_type": "claim",
                "claim": "Rate decreases Investment via credit channel with a lag of 2 ticks",
                "evidence": "Effect size 0.20 with a lag of 2 ticks.",
                "confidence": "high",
            }
        ]
        for ts in (None, "P1D", "P1W", "P1M"):
            prop = propose_model(claims, timestep=ts)
            edge = prop["candidate_edges"][0]
            self.assertEqual(edge["lag_ticks"], 2)
            self.assertEqual(edge["lag_unit"], "ticks")
            self.assertEqual(edge["lag_conversion_policy"], "explicit_ticks")

        # 2) Legacy replay fixture (schema-2.0-valid) replays identically without formula drift
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "legacy-valid"
            shutil.copytree(ROOT / "tests" / "fixtures" / "schema-2.0-valid", ws)
            proc = _run_cli("replay_simulation.py", ["--workspace", str(ws)])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            replay_doc = json.loads((ws / "replay-report.json").read_text(encoding="utf-8"))
            self.assertTrue(replay_doc.get("match"), replay_doc)
            self.assertTrue(replay_doc.get("result_hash_ok"), replay_doc)
            self.assertTrue(replay_doc.get("trace_ok"), replay_doc)

    def test_c03_unsupported_calendar_units_report_lag_gap_and_validator_lag_error(self) -> None:
        # 1) Unsupported calendar phrases in propose_model emit unknown_lag gap mentioning LAG
        for text in (
            "Rate hike reduces liquidity via reserve drain after 5 business days.",
            "Tax policy cuts capex via cashflow squeeze within 2 fiscal quarters.",
            "Tăng lãi suất làm giảm tín dụng qua chi phí vốn sau 3 ngày làm việc.",
        ):
            prop = propose_model([{"claim_id": "c-unsup", "claim": text, "evidence": text, "confidence": "medium"}], timestep="P1M")
            lag_gaps = [g for g in prop["gaps"] if g.get("gap_type") == "unknown_lag"]
            self.assertTrue(lag_gaps, f"Expected unknown_lag gap for: {text}")
            self.assertTrue(any("LAG" in str(g.get("description", "")) for g in lag_gaps), lag_gaps)

        # 2) Validator rejects unsupported lag_unit and malformed lag_duration with LAG error
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws-bad-lag"
            shutil.copytree(ROOT / "tests" / "fixtures" / "schema-2.0-valid", ws)
            edges_path = ws / "edges.json"
            edges = json.loads(edges_path.read_text(encoding="utf-8"))
            edges[0]["lag_unit"] = "business_days"
            edges[0]["lag_duration"] = "5_business_days"
            edges_path.write_text(json.dumps(edges, indent=2), encoding="utf-8")
            val = validate_workspace(ws, mode="draft")
            self.assertEqual(val["status"], "fail")
            lag_issues = [i for i in val["issues"] if i["code"] == "LAG"]
            self.assertGreaterEqual(len(lag_issues), 2, val["issues"])

    def test_w2_04_annotated_physical_lag_inconsistency_fails_closed_across_validate_and_compile(self) -> None:
        from repair_model_schema import repair_edges  # noqa: E402

        # 1) End-to-end P2M on P1M: lag_ticks=2 passes (4 steps, delivery-emission==2); lag_ticks=60 and 0 MUST fail closed
        for lag_val, should_pass in ((2, True), (60, False), (0, False)):
            with self.subTest(lag_ticks=lag_val):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    ledger = root / "m2.json"
                    ledger.write_text(
                        json.dumps(
                            [
                                {
                                    "claim_id": "claim:m2-check",
                                    "record_type": "claim",
                                    "claim": "Policy Rate decreases Output Gap via higher borrowing costs with a lag of 2 months",
                                    "evidence": "Rate hike lowers output gap by 0.30 with a lag of 2 months (2025-12-01, unit %, baseline 4.0).",
                                    "source_factor": "Policy Rate",
                                    "target_factor": "Output Gap",
                                    "sign": -1,
                                    "effect_size": 0.30,
                                    "mechanism": "higher borrowing costs suppressing investment demand",
                                    "observation_time": "2025-12-01",
                                    "node_measurements": {
                                        "factor:policy-rate": {"baseline": 4.0, "time": "2025-12-01", "unit": "%"},
                                        "factor:output-gap": {"baseline": 1.0, "time": "2025-12-01", "unit": "%"},
                                    },
                                    "confidence": "high",
                                }
                            ]
                        ),
                        encoding="utf-8",
                    )
                    ws = root / "ws"
                    res = rp.run_pipeline(
                        workspace=ws,
                        ledger=ledger,
                        ticks=6,
                        horizon="P6M",
                        timestep="P1M",
                        offline_provisional=True,
                        finalize=False,
                    )
                    self.assertTrue(res["ok"], res)
                    man_path = ws / "simulation-manifest.json"
                    man = json.loads(man_path.read_text(encoding="utf-8"))
                    man["execution"]["adaptive_scope"]["assessed"] = True
                    man_path.write_text(json.dumps(man, indent=2), encoding="utf-8")
                    edges_path = ws / "edges.json"
                    edges = json.loads(edges_path.read_text(encoding="utf-8"))
                    edges[0]["lag_ticks"] = lag_val
                    edges_path.write_text(json.dumps(edges, indent=2), encoding="utf-8")

                    c_proc = _run_cli("compile_model.py", ["--workspace", str(ws)])
                    v_draft = validate_workspace(ws, mode="draft")
                    if should_pass:
                        self.assertEqual(c_proc.returncode, 0, c_proc.stdout + c_proc.stderr)
                        s_proc = _run_cli(
                            "run_simulation.py",
                            ["--workspace", str(ws), "--mode", "deterministic", "--ticks", "6", "--seed", "42", "--sync-manifest-mode", "--regenerate-trace", "--json"],
                        )
                        self.assertEqual(s_proc.returncode, 0, s_proc.stdout + s_proc.stderr)
                        rp._sync_branch_ledger_from_run(ws)
                        self.assertEqual(_run_cli("replay_simulation.py", ["--workspace", str(ws)]).returncode, 0)
                        self.assertEqual(_run_cli("render_simulation_report.py", ["--workspace", str(ws)]).returncode, 0)
                        fin = _run_cli("finalize_simulation.py", ["--workspace", str(ws), "--complete", "--json"])
                        self.assertEqual(fin.returncode, 0, fin.stdout + fin.stderr)
                        v_fin = _run_cli(
                            "validate_simulation_artifacts.py",
                            ["--workspace", str(ws), "--mode", "final", "--require-report", "--json"],
                        )
                        self.assertEqual(v_fin.returncode, 0, v_fin.stdout + v_fin.stderr)
                        trace = json.loads((ws / "execution-trace.json").read_text(encoding="utf-8"))
                        steps = trace.get("steps") or []
                        self.assertEqual(len(steps), 4)
                        self.assertEqual({int(s["delivery_tick"]) - int(s["emission_tick"]) for s in steps}, {2})
                    else:
                        self.assertNotEqual(c_proc.returncode, 0, f"lag_ticks={lag_val} must fail compile_model")
                        self.assertIn("LAG", c_proc.stdout + c_proc.stderr)
                        self.assertEqual(v_draft["status"], "fail")
                        self.assertIn("LAG", v_draft.get("error_codes", []))
                        v_fin = validate_workspace(ws, mode="final", require_report=True)
                        self.assertEqual(v_fin["status"], "fail")
                        self.assertIn("LAG", v_fin.get("error_codes", []))

        # 2) repair_edges with known timestep converts ISO lag consistently with shared contract
        repaired, _ = repair_edges(
            [
                {
                    "id": "causal:a-to-b",
                    "from": "factor:a",
                    "to": "factor:b",
                    "sign": 1,
                    "base_strength": 0.4,
                    "lag": "P2M",
                }
            ],
            timestep="P1M",
        )
        self.assertEqual(repaired[0]["lag_ticks"], 2)
        self.assertEqual(repaired[0]["lag_duration"], "P2M")
        self.assertEqual(repaired[0]["lag_unit"], "months")
        self.assertEqual(repaired[0]["lag_conversion_policy"], "exact_calendar_ratio")


if __name__ == "__main__":
    unittest.main()
