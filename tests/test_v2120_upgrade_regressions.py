"""Regression tests for Aleph Skill v2.12.0 upgrades (#4 causal induction, #5 feedback, #6 domain packs, #7b adapters/gateway)."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import active_research_feedback  # noqa: E402
from aleph import PACKAGE_VERSION, VALIDATOR_VERSION  # noqa: E402
from aleph.adapters_registry import registry  # noqa: E402
from aleph.auto_causal import _split_causal_chain, propose_model  # noqa: E402
from aleph.packs import validate_all_packs  # noqa: E402
from aleph.research_feedback import (  # noqa: E402
    _extract_sensitivity_swings,
    generate_research_feedback,
)
from research_gateway import (  # noqa: E402
    COMMAND_ROUTES,
    ROUTE_SECRET_ENV_KEYS,
    _route_needs_network,
)
from run_pipeline import run_pipeline  # noqa: E402


class TestV2120UpgradeRegressions(unittest.TestCase):
    def test_version_constants_match_current_release(self) -> None:
        self.assertEqual(PACKAGE_VERSION, "2.13.0")
        self.assertEqual(VALIDATOR_VERSION, "2.13.0")

    def test_split_causal_chain_notes_and_bilingual_pack_ontology(self) -> None:
        chains = _split_causal_chain("Policy Rate -> Credit Spread -> Output Gap")
        self.assertEqual(chains, ["Policy Rate -> Credit Spread", "Credit Spread -> Output Gap"])

        rows = [
            {
                "claim_id": "CLM-VI-1",
                "record_type": "claim",
                "claim": "Lãi suất điều hành làm giảm lạm phát CPI",
                "notes": "causal_lag=2",
                "confidence": "high",
            },
            {
                "claim_id": "CLM-NOTE-1",
                "record_type": "claim",
                "claim": "Energy shock evidence",
                "notes": "causal: Giá dầu Brent -> Lạm phát CPI [polarity=positive, lag=1]",
                "confidence": "medium",
            },
        ]
        proposal = propose_model(rows, pack="economics")
        edges_by_pair = {(e["from"], e["to"]): e for e in proposal["candidate_edges"]}
        self.assertIn(("economics:policy_rate", "economics:cpi_inflation"), edges_by_pair)
        self.assertIn(("economics:brent_crude_price", "economics:cpi_inflation"), edges_by_pair)
        self.assertEqual(
            edges_by_pair[("economics:policy_rate", "economics:cpi_inflation")]["sign"],
            -1,
        )
        self.assertEqual(
            edges_by_pair[("economics:policy_rate", "economics:cpi_inflation")]["lag_ticks"],
            2,
        )

    def test_timeseries_multi_lag_and_partial_correlation_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "series.csv"
            # True fork: driver_z -> target_x (lag 0) and driver_z -> target_y (lag 0)
            # plus lagged causal edge driver_z(t-2) -> delayed_w(t)
            z_series = [1.0, 4.0, 2.0, 7.0, 3.0, 9.0, 4.0, 12.0, 6.0, 15.0, 8.0, 18.0]
            nx = [0.0, 1.5, -1.2, 2.1, -2.0, 1.4, -1.1, 0.3, 2.2, -1.5, 1.0, -2.1]
            ny = [1.1, -1.4, 2.0, -1.0, 0.4, -2.2, 1.8, -1.1, 1.3, -2.0, 0.2, 2.1]
            rows = []
            for t_idx in range(len(z_series)):
                z = z_series[t_idx]
                x = 10.0 + 2.0 * z + nx[t_idx]
                y = 20.0 + 3.0 * z + ny[t_idx]
                z_lag2 = z_series[t_idx - 2] if t_idx >= 2 else z_series[0]
                w = 5.0 + 1.5 * z_lag2
                rows.append(
                    {
                        "period": f"2025-{t_idx + 1:02d}",
                        "driver_z": f"{z:.4f}",
                        "target_x": f"{x:.4f}",
                        "target_y": f"{y:.4f}",
                        "delayed_w": f"{w:.4f}",
                    }
                )
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(
                    fh, fieldnames=["period", "driver_z", "target_x", "target_y", "delayed_w"]
                )
                writer.writeheader()
                writer.writerows(rows)

            proposal = propose_model(csv_path, max_lag=3)
            edges = proposal["candidate_edges"]
            self.assertTrue(
                any(
                    e["from"] == "factor:driver-z"
                    and e["to"] == "factor:delayed-w"
                    and e.get("lag_ticks", 0) >= 2
                    for e in edges
                ),
                edges,
            )

    def test_research_feedback_prioritization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir(parents=True, exist_ok=True)
            (ws / "nodes.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "factor:driver",
                            "name": "Driver",
                            "role": "exogenous",
                            "datatype": "continuous",
                            "unit": "index",
                            "baseline": 2.0,
                            "bounds": [0, 10],
                            "confidence": 0.9,
                        },
                        {
                            "id": "factor:mid",
                            "name": "Intermediate",
                            "role": "endogenous",
                            "datatype": "continuous",
                            "unit": "index",
                            "baseline": 1.0,
                            "bounds": [0, 10],
                            "status": "assumption",
                            "confidence": 0.3,
                        },
                        {
                            "id": "factor:outcome",
                            "name": "Outcome",
                            "role": "endogenous",
                            "datatype": "continuous",
                            "unit": "index",
                            "baseline": 1.0,
                            "bounds": [0, 100],
                            "confidence": 0.5,
                        },
                    ]
                ),
                encoding="utf-8",
            )
            (ws / "edges.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "causal:high-cert",
                            "from": "factor:driver",
                            "to": "factor:outcome",
                            "relation": "increases",
                            "sign": 1,
                            "base_strength": 0.5,
                            "evidence_confidence": 0.95,
                            "lag_ticks": 0,
                            "transform": "linear",
                        },
                        {
                            "id": "causal:low-cert",
                            "from": "factor:mid",
                            "to": "factor:outcome",
                            "relation": "increases",
                            "sign": 1,
                            "base_strength": 0.8,
                            "evidence_confidence": 0.2,
                            "lag_ticks": 0,
                            "transform": "linear",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            (ws / "assumptions.json").write_text(
                json.dumps(
                    {"gaps": [{"gap_id": "gap:1", "target_id": "causal:low-cert", "gap_type": "unknown_lag"}]}
                ),
                encoding="utf-8",
            )
            fb = generate_research_feedback(ws, top_k=3)
            self.assertEqual(fb["schema_version"], "aleph.research-feedback/v1")
            self.assertEqual(fb["top_uncertainties"][0]["target_id"], "causal:low-cert")
            self.assertIn("en", fb["top_uncertainties"][0]["suggested_queries"])
            self.assertIn("vi", fb["top_uncertainties"][0]["suggested_queries"])

    def test_domain_packs_calibrated_and_validated(self) -> None:
        summary = validate_all_packs(ROOT)
        self.assertTrue(summary["ok"], summary)
        self.assertTrue(summary["all_validated"], summary)
        by_name = {p["name"]: p for p in summary["packs"]}
        self.assertEqual(by_name["economics"]["maturity"], "calibrated")
        self.assertEqual(by_name["climate"]["maturity"], "calibrated")
        self.assertEqual(by_name["climate"]["hindcast_cases"], 30)
        for name in ("technology", "policy", "geopolitics", "healthcare", "history"):
            self.assertEqual(by_name[name]["maturity"], "validated", name)

    def test_adapters_and_gateway_sync(self) -> None:
        reg = registry()
        adapters = reg["adapters"]
        self.assertIn("antigravity", adapters)
        self.assertIn("gemini-task", adapters)
        self.assertEqual(adapters["antigravity"]["kind"], "native")
        self.assertEqual(adapters["gemini-task"]["kind"], "external")
        for key in ("TAVILY_API_KEY", "SERPER_API_KEY", "GITHUB_TOKEN", "GEMINI_API_KEY"):
            self.assertIn(key, ROUTE_SECRET_ENV_KEYS)
        embed_route = COMMAND_ROUTES["research:embed"]
        self.assertIn("GEMINI_API_KEY", embed_route.get("env_allow", ()))
        self.assertTrue(_route_needs_network(embed_route, ["--backend", "gemini"]))

    def test_sibling_causal_claims_rel_chain_and_notes_kv(self) -> None:
        rel_chain = _split_causal_chain(
            "Policy Rate increases Bond Yields, which decreases Investment"
        )
        self.assertEqual(
            rel_chain,
            ["Policy Rate increases Bond Yields", "Bond Yields decreases Investment"],
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ledger_csv = d / "claims.csv"
            d_research_14_fields = [
                "claim_id", "claim", "sub_question", "source_title", "source_url",
                "source_type", "date_published", "date_accessed", "access_method",
                "evidence", "quote_or_anchor", "contradiction", "confidence", "notes",
            ]
            with ledger_csv.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=d_research_14_fields)
                writer.writeheader()
                for row in (
                    {
                        "claim_id": "CLM-SIB-1",
                        "claim": "Monetary tightening affects inflation",
                        "source_url": "https://example.org/sib-1",
                        "evidence": "Monetary tightening affects inflation",
                        "confidence": "high",
                        "notes": "",
                    },
                    {
                        "claim_id": "CLM-KV-1",
                        "claim": "Global surface temperature shifts monsoon rainfall",
                        "source_url": "https://example.org/kv-1",
                        "evidence": "Global surface temperature shifts monsoon rainfall",
                        "confidence": "medium",
                        "notes": "causal_src=global surface temperature; causal_tgt=monsoon precipitation; causal_sign=negative; causal_lag=1",
                    },
                    {
                        "claim_id": "CLM-CHAIN-1",
                        "claim": "Policy Rate increases Bond Yields, which decreases Investment",
                        "source_url": "https://example.org/chain-1",
                        "evidence": "Policy Rate increases Bond Yields, which decreases Investment",
                        "confidence": "medium",
                        "notes": "",
                    },
                ):
                    full_row = {k: "" for k in d_research_14_fields}
                    full_row.update(
                        sub_question="Q1",
                        source_title="Synthetic",
                        source_type="official",
                        date_published="2025-01-01",
                        date_accessed="2026-01-01",
                        access_method="api_fetch",
                        quote_or_anchor=row["evidence"],
                        contradiction="none",
                    )
                    full_row.update(row)
                    writer.writerow(full_row)

            (d / "causal-claims.json").write_text(
                json.dumps(
                    {
                        "schema_version": "d-research.causal-claims/v1",
                        "claims": [
                            {
                                "claim_id": "CLM-SIB-1",
                                "source_factor": "Policy Rate",
                                "target_factor": "CPI Inflation",
                                "sign": -1,
                                "lag": 2,
                                "unit": "%",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            prop = propose_model(ledger_csv, pack="auto")
            edges_by_pair = {(e["from"], e["to"]): e for e in prop["candidate_edges"]}
            self.assertIn(("economics:policy_rate", "economics:cpi_inflation"), edges_by_pair)
            self.assertIn(
                ("climate:global_temp_anomaly", "climate:monsoon_precipitation"),
                edges_by_pair,
            )
            self.assertEqual(
                edges_by_pair[("climate:global_temp_anomaly", "climate:monsoon_precipitation")][
                    "sign"
                ],
                -1,
            )
            self.assertEqual(
                edges_by_pair[("climate:global_temp_anomaly", "climate:monsoon_precipitation")][
                    "lag_ticks"
                ],
                1,
            )
            self.assertIn(("economics:policy_rate", "factor:bond-yields"), edges_by_pair)
            self.assertIn(("factor:bond-yields", "factor:investment"), edges_by_pair)

    def test_feedback_extractors_cli_and_pipeline_emission(self) -> None:
        oat = _extract_sensitivity_swings(
            {"effects": {"causal:a": {"abs_max": 0.42}, "causal:b": {"swing": -0.15}}}
        )
        self.assertAlmostEqual(oat["causal:a"], 0.42)
        self.assertAlmostEqual(oat["causal:b"], 0.15)

        morris = _extract_sensitivity_swings(
            {
                "analysis": {
                    "summary": {"causal:x": {"mu_star": 0.77}},
                    "rankings": [{"edge_id": "causal:y", "sensitivity_swing": 0.33}],
                }
            }
        )
        self.assertAlmostEqual(morris["causal:x"], 0.77)
        self.assertAlmostEqual(morris["causal:y"], 0.33)

        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            with mock.patch.object(sys, "argv", ["active_research_feedback.py", "--self-test"]):
                self.assertEqual(active_research_feedback.main(), 0)
            with mock.patch.object(sys, "argv", ["active_research_feedback.py"]):
                self.assertEqual(active_research_feedback.main(), 2)

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "pipe-ws"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                res = run_pipeline(
                    workspace=ws,
                    ticks=3,
                    offline_provisional=True,
                    emit_research_feedback=True,
                )
            self.assertTrue(res["ok"], res)
            self.assertIn("research-feedback.json", res["artifacts"])
            fb_file = ws / "research-feedback.json"
            self.assertTrue(fb_file.is_file())

            sens_file = ws / "sens.json"
            sens_file.write_text(
                json.dumps({"rankings": [{"edge_id": "causal:driver-to-outcome", "swing": 0.9}]}),
                encoding="utf-8",
            )
            out_file = ws / "cli-fb.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with mock.patch.object(
                    sys,
                    "argv",
                    [
                        "active_research_feedback.py",
                        "--workspace",
                        str(ws),
                        "--sensitivity",
                        str(sens_file),
                        "--out",
                        str(out_file),
                        "--top-k",
                        "2",
                    ],
                ):
                    self.assertEqual(active_research_feedback.main(), 0)
            self.assertTrue(out_file.is_file())

    def test_csv_ledger_handoff_to_run_pipeline_with_feedback(self) -> None:
        ledger_helper = ROOT / "components" / "d-research" / "scripts" / "evidence_ledger.py"
        self.assertTrue(ledger_helper.is_file())
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            shard_en = td_path / "shard-en.csv"
            shard_vi = td_path / "shard-vi.csv"
            merged_csv = td_path / "merged.csv"
            ws = td_path / "e2e-ws"
            env = {**os.environ, "D_RESEARCH_LEDGER_KEY": "test-hmac-secret-key"}

            for p in (shard_en, shard_vi):
                proc_init = subprocess.run(
                    [sys.executable, str(ledger_helper), "init", "--out", str(p)],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(proc_init.returncode, 0)

            en_payload = json.dumps(
                {
                    "claim": "Policy Rate decreases Housing Starts via higher mortgage costs",
                    "source_url": "https://example.org/en-rate",
                    "evidence": "A 50 bps policy rate hike lowers housing starts by 0.40 after 1 tick (2025-01-01, unit %).",
                    "notes": "causal_src=policy_rate; causal_tgt=housing_starts; causal_sign=negative; effect_size=0.40; lag_ticks=1",
                }
            )
            vi_payload = json.dumps(
                {
                    "claim": "Lãi suất điều hành tăng làm giảm đầu tư xây dựng qua chi phí vay vốn",
                    "source_url": "https://example.org/vi-rate",
                    "evidence": "Tăng lãi suất 0,5% làm giảm đầu tư xây dựng hệ số 0.30 sau 1 tháng (2025-02-01, unit %).",
                    "notes": "causal_src=policy_rate; causal_tgt=construction_investment; causal_sign=negative; effect_size=0.30; lag_ticks=1",
                },
                ensure_ascii=False,
            )
            for shard, payload in ((shard_en, en_payload), (shard_vi, vi_payload)):
                proc_app = subprocess.run(
                    [
                        sys.executable,
                        str(ledger_helper),
                        "append",
                        "--file",
                        str(shard),
                        "--row-json",
                        payload,
                        "--fill-defaults",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(proc_app.returncode, 0)

            subprocess.run(
                [sys.executable, str(ledger_helper), "merge", "--inputs", str(shard_en), str(shard_vi), "--out", str(merged_csv)],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            subprocess.run(
                [sys.executable, str(ledger_helper), "sign", "--file", str(merged_csv), "--key-env", "D_RESEARCH_LEDGER_KEY"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            with (
                mock.patch.dict(os.environ, {"D_RESEARCH_LEDGER_KEY": "test-hmac-secret-key"}),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                res = run_pipeline(
                    workspace=ws,
                    ledger=merged_csv,
                    ticks=4,
                    offline_provisional=True,
                    emit_research_feedback=True,
                )

            self.assertTrue(res["ok"], res)
            self.assertTrue((ws / "REPORT.md").is_file())
            self.assertTrue((ws / "research-feedback.json").is_file())
            val_report = json.loads((ws / "validation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(val_report.get("status"), "pass", val_report)
            nodes = json.loads((ws / "nodes.json").read_text(encoding="utf-8"))
            node_ids = {n["id"] for n in nodes}
            self.assertIn("factor:policy-rate", node_ids)
            self.assertIn("factor:housing-starts", node_ids)
            self.assertIn("factor:construction-investment", node_ids)
            self.assertNotIn("factor:example", node_ids)


if __name__ == "__main__":
    unittest.main()
