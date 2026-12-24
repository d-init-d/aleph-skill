"""Upgrade Batch 1 (Workstream A) regression & acceptance tests:
A01 evidence resolution/hydration/branch lineage, A02 assumption-only & provenance validation,
A03 checkpoint-verified finalization & atomic rollback, A04 tier parity, and real CLI checks.
"""
from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import aleph.finalize as finalize_mod  # noqa: E402
import run_pipeline as rp  # noqa: E402
from aleph.finalize import finalize_workspace  # noqa: E402
from aleph.validator import validate_workspace  # noqa: E402


def _run_cli(script_name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script_name), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _rebuild_numerical_artifacts(ws: Path, *, mode: str = "deterministic", ticks: int = 4) -> None:
    """Compile, run simulation, sync branch ledger, replay, and render report for a workspace."""
    for script, args in (
        ("compile_model.py", ["--workspace", str(ws)]),
        (
            "run_simulation.py",
            [
                "--workspace",
                str(ws),
                "--mode",
                mode,
                "--ticks",
                str(ticks),
                "--seed",
                "42",
                "--sync-manifest-mode",
                "--regenerate-trace",
                "--json",
            ],
        ),
    ):
        proc = _run_cli(script, args)
        if proc.returncode != 0:
            raise AssertionError(f"{script} failed: {proc.stdout}\n{proc.stderr}")
    rp._sync_branch_ledger_from_run(ws)
    for script, args in (
        ("replay_simulation.py", ["--workspace", str(ws)]),
        ("render_simulation_report.py", ["--workspace", str(ws)]),
    ):
        proc = _run_cli(script, args)
        if proc.returncode != 0:
            raise AssertionError(f"{script} failed: {proc.stdout}\n{proc.stderr}")


def _write_evidence_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=rp._EVIDENCE_CSV_FIELDNAMES)
        writer.writeheader()
        for r in rows:
            row = {k: "" for k in rp._EVIDENCE_CSV_FIELDNAMES}
            row.update(
                {
                    "claim": "Empirical claim record",
                    "source": "https://example.org/source",
                    "source_type": "official",
                    "source_tier": "primary",
                    "date": "2025-12-01",
                    "retrieved_at": "2026-01-01T00:00:00Z",
                    "access_method": "http_get",
                    "retrieval_status": "opened",
                    "quote_or_value": "Measured empirical value",
                    "confidence": "0.85",
                    "contradiction_status": "no-conflict-found",
                    "notes": "",
                }
            )
            row.update(r)
            writer.writerow(row)


def _build_offline_assumption_workspace(ws: Path) -> Path:
    bundle = {
        "nodes": [
            {
                "id": "factor:policy_rate",
                "name": "Policy Rate",
                "role": "exogenous",
                "scale": "level",
                "baseline": 4.0,
                "status": "assumption",
                "assumption_ref": "assumption:change-point",
            },
            {
                "id": "factor:housing_starts",
                "name": "Housing Starts",
                "role": "endogenous",
                "scale": "level",
                "baseline": 100.0,
                "status": "assumption",
                "assumption_ref": "assumption:change-point",
            },
        ],
        "edges": [
            {
                "id": "causal:rate-to-housing",
                "from": "factor:policy_rate",
                "to": "factor:housing_starts",
                "sign": -1,
                "base_strength": 0.4,
                "lag_ticks": 1,
                "assumption_ref": "assumption:change-point",
            }
        ],
        "interventions": [
            {
                "id": "intervention:hike",
                "target": "factor:policy_rate",
                "op": "add",
                "value": 1.0,
                "start_tick": 0,
            }
        ],
    }
    bundle_path = ws.parent / "assumption_bundle.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    res = rp.run_pipeline(
        workspace=ws,
        from_llm_json=bundle_path,
        mode="deterministic",
        ticks=4,
        offline_provisional=True,
        finalize=False,
    )
    if not res["ok"]:
        raise AssertionError(f"failed building offline assumption workspace: {res}")
    return ws


class UpgradeProvenanceAndFinalizationTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # A01: Evidence resolver, hydration, incomplete/zero-edge, branch sync
    # ------------------------------------------------------------------
    def test_a01_resolver_missing_bad_mixed_reorder_and_alias(self) -> None:
        valid = {"evidence:e1", "evidence:e2", "evidence:C-101"}
        claim_map = {"e1": "evidence:e1", "e2": "evidence:e2", "C-101": "evidence:C-101"}

        # Missing / empty input -> never falls back to first row
        empty_res = rp._resolve_evidence_ids([], valid_ev_set=valid, claim_id_map=claim_map)
        self.assertEqual(empty_res["resolved_ids"], [])
        self.assertEqual(empty_res["unresolved_ids"], [])
        self.assertEqual(empty_res["raw_input_ids"], [])

        # Bad ID only -> preserved in unresolved_ids with UNKNOWN_REF, never first-row fallback
        bad_res = rp._resolve_evidence_ids(["evidence:does-not-exist"], valid_ev_set=valid, claim_id_map=claim_map)
        self.assertEqual(bad_res["resolved_ids"], [])
        self.assertEqual(bad_res["unresolved_ids"], ["evidence:does-not-exist"])
        self.assertIn("UNKNOWN_REF", bad_res["reason_codes"])

        # Mixed valid + bad + reordered -> order preserved, bad ID NOT silently dropped
        mixed_res = rp._resolve_evidence_ids(
            ["evidence:e2", "evidence:missing-404", "evidence:e1"],
            valid_ev_set=valid,
            claim_id_map=claim_map,
        )
        self.assertEqual(mixed_res["resolved_ids"], ["evidence:e2", "evidence:e1"])
        self.assertEqual(mixed_res["unresolved_ids"], ["evidence:missing-404"])
        self.assertIn("UNKNOWN_REF", mixed_res["reason_codes"])
        self.assertEqual(mixed_res["raw_input_ids"], ["evidence:e2", "evidence:missing-404", "evidence:e1"])

        # Unique verified alias claim_id -> evidence:<claim_id>
        alias_res = rp._resolve_evidence_ids(["C-101"], valid_ev_set=valid, claim_id_map=claim_map)
        self.assertEqual(alias_res["resolved_ids"], ["evidence:C-101"])
        self.assertEqual(alias_res["unresolved_ids"], [])
        self.assertIn("ALIAS_CLAIM_ID_TO_EVIDENCE", alias_res["reason_codes"])

        # Ambiguous bare key -> never guessed, stays unresolved with AMBIGUOUS_EVIDENCE_ALIAS
        ambig_res = rp._resolve_evidence_ids(
            ["C-999"],
            valid_ev_set={"evidence:C-999", "evidence:claim:C-999"},
            claim_id_map={},
            ambiguous_bare_keys={"C-999"},
        )
        self.assertEqual(ambig_res["resolved_ids"], [])
        self.assertEqual(ambig_res["unresolved_ids"], ["C-999"])
        self.assertIn("AMBIGUOUS_EVIDENCE_ALIAS", ambig_res["reason_codes"])

        # Forbidden sentinel ID is never resolved even if injected
        sent_res = rp._resolve_evidence_ids(
            ["evidence:offline-baseline"],
            valid_ev_set={"evidence:offline-baseline", "evidence:e1"},
        )
        self.assertEqual(sent_res["resolved_ids"], [])
        self.assertEqual(sent_res["unresolved_ids"], ["evidence:offline-baseline"])
        self.assertIn("ASSUMPTION_PROVENANCE", sent_res["reason_codes"])

    def test_a01_ingest_llm_json_no_sentinel_and_preserves_bad_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws-bad"
            bundle = {
                "evidence_rows": [
                    {
                        "evidence_id": "evidence:real-1",
                        "claim": "Real empirical baseline",
                        "source": "https://example.org/real",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "4.0%",
                        "confidence": "0.85",
                        "contradiction_status": "no-conflict-found",
                    }
                ],
                "nodes": [
                    {
                        "id": "factor:rate",
                        "role": "exogenous",
                        "scale": "level",
                        "baseline": 4.0,
                        "status": "fact",
                        "evidence_ids": ["evidence:real-1", "evidence:bogus-999"],
                    },
                    {
                        "id": "factor:gap",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 1.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:real-1"],
                    },
                ],
                "edges": [
                    {
                        "id": "causal:rate-to-gap",
                        "from": "factor:rate",
                        "to": "factor:gap",
                        "sign": -1,
                        "base_strength": 0.3,
                        "lag_ticks": 1,
                        "evidence": ["evidence:real-1"],
                    }
                ],
            }
            bpath = root / "bundle.json"
            bpath.write_text(json.dumps(bundle), encoding="utf-8")
            res = rp.run_pipeline(
                workspace=ws,
                from_llm_json=bpath,
                mode="deterministic",
                ticks=3,
                offline_provisional=True,
                finalize=False,
            )
            # Validation MUST fail because evidence:bogus-999 was preserved (not silently dropped or turned into assumption)
            self.assertFalse(res["ok"])
            self.assertTrue(any(item["unresolved_ids"] == ["evidence:bogus-999"] for item in res.get("resolution_audit", [])))
            nodes = json.loads((ws / "nodes.json").read_text(encoding="utf-8"))
            rate_node = next(n for n in nodes if n["id"] == "factor:rate")
            self.assertIn("evidence:bogus-999", rate_node["evidence_ids"])
            self.assertNotIn("assumption_ref", rate_node)
            val = validate_workspace(ws, mode="draft")
            codes = {iss["code"] for iss in val["issues"]}
            self.assertIn("UNKNOWN_REF", codes)
            # Verify no offline-baseline sentinel exists in evidence-map.csv
            self.assertNotIn("evidence:offline-baseline", (ws / "evidence-map.csv").read_text(encoding="utf-8"))

    def test_a01_incomplete_edge_not_promoted_and_zero_edge_template_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Incomplete edge (missing mechanism & lag) must fail at hydrate-model, never promoted
            ledger_incomplete = root / "incomplete.json"
            ledger_incomplete.write_text(
                json.dumps(
                    [
                        {
                            "claim_id": "C-INC-1",
                            "record_type": "claim",
                            "claim": "Tariffs increase Inflation",
                            "evidence": "Tariffs raise prices.",
                            "confidence": "medium",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            ws_inc = root / "ws-inc"
            res = rp.run_pipeline(
                workspace=ws_inc,
                ledger=ledger_incomplete,
                ticks=4,
                offline_provisional=True,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res.get("failed_stage"), "hydrate-model")
            self.assertIn("INCOMPLETE", res.get("reason_codes", []))

            # 2) Direct _hydrate_ledger_workspace_after_apply on zero-edge template workspace must NOT stamp real evidence
            ws_zero = root / "ws-zero"
            proc = _run_cli(
                "init_simulation_workspace.py",
                ["--workspace", str(ws_zero), "--force", "--offline-provisional", "--offline-reason", "zero-edge test"],
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            _write_evidence_csv(ws_zero / "evidence-map.csv", [{"evidence_id": "evidence:C-REAL-1"}])
            hyd = rp._hydrate_ledger_workspace_after_apply(
                ws_zero,
                apply_stdout=json.dumps({"runnable": False, "admitted_edge_count": 0}),
                mode="deterministic",
                formula_version="2.2.0",
            )
            self.assertFalse(hyd["ok"])
            self.assertTrue(
                bool(set(hyd.get("reason_codes", [])) & {"INCOMPLETE", "NO_ADMITTED_CAUSAL_EDGES"}),
                hyd,
            )
            edges_after = json.loads((ws_zero / "edges.json").read_text(encoding="utf-8"))
            for e in edges_after:
                self.assertNotIn("evidence:C-REAL-1", e.get("evidence", []))

    def test_a01_engine_derived_branch_lineage_and_no_first_row_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _build_offline_assumption_workspace(Path(td) / "ws-assumption")
            # Branch ledger must have engine_derived lineage hashes and evidence_ids=[]
            bl = json.loads((ws / "branch-ledger.json").read_text(encoding="utf-8"))
            model_doc = json.loads((ws / "simulation-model.json").read_text(encoding="utf-8"))
            run_doc = json.loads((ws / "simulation-run.json").read_text(encoding="utf-8"))
            br = bl["branches"][0]
            self.assertEqual(br["derivation"], "engine_derived")
            self.assertEqual(br["evidence_ids"], [])
            self.assertEqual(br["model_hash"], model_doc["model_hash"])
            self.assertEqual(br["run_hash"], run_doc["result_hash"])
            self.assertEqual(len(br["trace_hash"]), 64)
            self.assertTrue(br.get("representative_run"))

            # Stale model_hash on engine_derived branch must be caught by validator (STALE_ARTIFACT)
            bl["branches"][0]["model_hash"] = "0" * 64
            (ws / "branch-ledger.json").write_text(json.dumps(bl, indent=2), encoding="utf-8")
            val_stale = validate_workspace(ws, mode="draft")
            self.assertEqual(val_stale["status"], "fail")
            self.assertIn("STALE_ARTIFACT", {i["code"] for i in val_stale["issues"]})

            # Even if an unrelated evidence row exists in evidence-map.csv while edge has evidence=[],
            # _sync_branch_ledger_from_run must NOT inherit that unrelated first row.
            _write_evidence_csv(ws / "evidence-map.csv", [{"evidence_id": "evidence:unrelated-first-row"}])
            rp._sync_branch_ledger_from_run(ws)
            bl2 = json.loads((ws / "branch-ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(bl2["branches"][0]["evidence_ids"], [])

    # ------------------------------------------------------------------
    # A02: Provenance validation (fact, assumption-only, mixed, offline flag)
    # ------------------------------------------------------------------
    def test_a02_fact_assumption_only_mixed_and_offline_flag_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = _build_offline_assumption_workspace(root / "ws-a02")

            # 1) Valid offline assumption-only workspace passes draft & final after finalize
            fin = finalize_workspace(ws, complete=True)
            self.assertTrue(fin["ok"], fin)
            v_fin = validate_workspace(ws, mode="final", require_report=True)
            self.assertEqual(v_fin["status"], "pass", v_fin["issues"])

            # 2) Fact node without evidence is strictly blocked (FACT_PROVENANCE) even under offline_provisional=True
            nodes = json.loads((ws / "nodes.json").read_text(encoding="utf-8"))
            nodes[0]["status"] = "fact"
            (ws / "nodes.json").write_text(json.dumps(nodes, indent=2), encoding="utf-8")
            v_fact = validate_workspace(ws, mode="draft")
            self.assertEqual(v_fact["status"], "fail")
            self.assertIn("FACT_PROVENANCE", {i["code"] for i in v_fact["issues"]})

            # 3) Undeclared assumption_ref fails with ASSUMPTION_PROVENANCE
            nodes[0]["status"] = "assumption"
            nodes[0]["assumption_ref"] = "assumption:not-declared-in-manifest"
            (ws / "nodes.json").write_text(json.dumps(nodes, indent=2), encoding="utf-8")
            v_aref = validate_workspace(ws, mode="draft")
            self.assertEqual(v_aref["status"], "fail")
            self.assertIn("ASSUMPTION_PROVENANCE", {i["code"] for i in v_aref["issues"]})

            # 4) Fabricated evidence:offline-baseline in evidence-map.csv is strictly forbidden
            nodes[0]["assumption_ref"] = "assumption:change-point"
            (ws / "nodes.json").write_text(json.dumps(nodes, indent=2), encoding="utf-8")
            _write_evidence_csv(ws / "evidence-map.csv", [{"evidence_id": "evidence:offline-baseline"}])
            v_sent = validate_workspace(ws, mode="draft")
            self.assertEqual(v_sent["status"], "fail")
            self.assertIn("ASSUMPTION_PROVENANCE", {i["code"] for i in v_sent["issues"]})

            # 5) Mixed workspace (real evidence on fact node + assumption_ref on assumption node) passes
            ws_mixed = _build_offline_assumption_workspace(root / "ws-a02-mixed")
            _write_evidence_csv(ws_mixed / "evidence-map.csv", [{"evidence_id": "evidence:e-real-1"}])
            m_nodes = json.loads((ws_mixed / "nodes.json").read_text(encoding="utf-8"))
            m_nodes[0]["status"] = "fact"
            m_nodes[0]["evidence_ids"] = ["evidence:e-real-1"]
            m_nodes[0].pop("assumption_ref", None)
            m_nodes[1]["status"] = "assumption"
            m_nodes[1]["evidence_ids"] = []
            m_nodes[1]["assumption_ref"] = "assumption:change-point"
            (ws_mixed / "nodes.json").write_text(json.dumps(m_nodes, indent=2), encoding="utf-8")
            m_edges = json.loads((ws_mixed / "edges.json").read_text(encoding="utf-8"))
            m_edges[0]["evidence"] = ["evidence:e-real-1"]
            (ws_mixed / "edges.json").write_text(json.dumps(m_edges, indent=2), encoding="utf-8")
            _rebuild_numerical_artifacts(ws_mixed)
            v_mixed = validate_workspace(ws_mixed, mode="draft")
            self.assertEqual(v_mixed["status"], "pass", v_mixed["issues"])

            # 6) Incomplete draft edge cannot pass mode="final"
            m_edges[0]["status"] = "incomplete"
            (ws_mixed / "edges.json").write_text(json.dumps(m_edges, indent=2), encoding="utf-8")
            v_inc_final = validate_workspace(ws_mixed, mode="final", require_report=True)
            self.assertEqual(v_inc_final["status"], "fail")
            self.assertIn("INCOMPLETE", {i["code"] for i in v_inc_final["issues"]})

    # ------------------------------------------------------------------
    # A03: Checkpoint verification on --complete & atomic rollback
    # ------------------------------------------------------------------
    def test_a03_checkpoint_applicability_and_missing_artifact_blocks_complete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = _build_offline_assumption_workspace(root / "ws-cp")

            # Missing checkpoint precondition: adaptive_scope.assessed = False -> --complete MUST fail & rollback
            manifest_path = ws / "simulation-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["execution"]["adaptive_scope"]["assessed"] = False
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            before_bytes = manifest_path.read_bytes()

            fin_fail = finalize_workspace(ws, complete=True)
            self.assertFalse(fin_fail["ok"])
            self.assertIn("INCOMPLETE", fin_fail.get("validation", {}).get("error_codes", []))
            self.assertEqual(manifest_path.read_bytes(), before_bytes)
            self.assertFalse((ws / "validation-receipt.json").exists())

            # Restore adaptive_scope.assessed = True -> --complete succeeds with accurate applicability table
            manifest["execution"]["adaptive_scope"]["assessed"] = True
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            fin_ok = finalize_workspace(ws, complete=True)
            self.assertTrue(fin_ok["ok"], fin_ok)

            manifest_after = json.loads(manifest_path.read_text(encoding="utf-8"))
            cps = manifest_after["execution"]["checkpoints"]
            audit = manifest_after["execution"]["checkpoint_audit"]
            # Applicable checkpoints verified True
            for cp_name in ("initialized", "scope_assessed", "graph_built", "propagated", "branched", "validated"):
                self.assertTrue(cps[cp_name], cp_name)
                self.assertTrue(audit[cp_name]["applicable"], cp_name)
                self.assertEqual(audit[cp_name]["status"], "verified", cp_name)
            # Inapplicable checkpoints MUST be False with explicit reason
            self.assertFalse(cps["human_tracks_completed"])
            self.assertFalse(audit["human_tracks_completed"]["applicable"])
            self.assertEqual(audit["human_tracks_completed"]["status"], "not_applicable")
            self.assertEqual(audit["human_tracks_completed"]["reason"], "no_actors_declared")

            self.assertFalse(cps["baseline_researched"])
            self.assertFalse(audit["baseline_researched"]["applicable"])
            self.assertEqual(audit["baseline_researched"]["status"], "not_applicable")
            self.assertEqual(audit["baseline_researched"]["reason"], "offline_provisional_assumption_only_workspace")

            # Tampering inapplicable checkpoint back to True must fail final validation
            manifest_after["execution"]["checkpoints"]["human_tracks_completed"] = True
            manifest_path.write_text(json.dumps(manifest_after, indent=2), encoding="utf-8")
            v_tampered = validate_workspace(ws, mode="final", require_report=True)
            self.assertEqual(v_tampered["status"], "fail")
            self.assertIn("INCOMPLETE", {i["code"] for i in v_tampered["issues"]})

    def test_a03_atomic_rollback_on_mid_write_and_postvalidation_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = _build_offline_assumption_workspace(root / "ws-rb")
            manifest_path = ws / "simulation-manifest.json"
            orig_manifest_bytes = manifest_path.read_bytes()

            # 1) Mid-write failure when writing quality-receipt.json -> rolled back atomically
            real_write_bytes = finalize_mod.write_bytes_atomic

            def _fail_on_quality_receipt(path: Path, data: bytes) -> None:
                if path.name == "quality-receipt.json":
                    raise OSError("simulated disk write failure")
                real_write_bytes(path, data)

            with mock.patch.object(finalize_mod, "write_bytes_atomic", side_effect=_fail_on_quality_receipt):
                fin_mid = finalize_workspace(ws, complete=True)

            self.assertFalse(fin_mid["ok"])
            self.assertTrue(fin_mid.get("rolled_back"))
            self.assertEqual(manifest_path.read_bytes(), orig_manifest_bytes)
            self.assertFalse((ws / "validation-receipt.json").exists())
            self.assertFalse((ws / "quality-receipt.json").exists())

            # 2) Post-validation failure restores manifest and pre-existing receipts byte-for-byte
            fin1 = finalize_workspace(ws, complete=True)
            self.assertTrue(fin1["ok"], fin1)
            snap_manifest = manifest_path.read_bytes()
            snap_vrec = (ws / "validation-receipt.json").read_bytes()
            snap_qrec = (ws / "quality-receipt.json").read_bytes()

            real_validate = finalize_mod.validate_workspace

            def _fail_on_postvalidate(*args, **kwargs):
                if kwargs.get("mode") == "final" and kwargs.get("require_receipts"):
                    return {"status": "fail", "issues": [{"code": "SIMULATED_POSTVAL_FAIL", "severity": "error"}]}
                return real_validate(*args, **kwargs)

            with mock.patch.object(finalize_mod, "validate_workspace", side_effect=_fail_on_postvalidate):
                fin2 = finalize_workspace(ws, complete=True)
            self.assertFalse(fin2["ok"])
            self.assertTrue(fin2.get("rolled_back"))
            self.assertEqual(manifest_path.read_bytes(), snap_manifest)
            self.assertEqual((ws / "validation-receipt.json").read_bytes(), snap_vrec)
            self.assertEqual((ws / "quality-receipt.json").read_bytes(), snap_qrec)

    # ------------------------------------------------------------------
    # A04: Tier parity across online vs offline x tiers
    # ------------------------------------------------------------------
    def test_a04_tier_parity_offline_and_online_across_all_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) Offline provisional workspace -> all 6 surfaces agree on "limited"
            ws_off = _build_offline_assumption_workspace(root / "ws-off")
            fin_off = finalize_workspace(ws_off, complete=True)
            self.assertTrue(fin_off["ok"], fin_off)
            man_off = json.loads((ws_off / "simulation-manifest.json").read_text(encoding="utf-8"))
            qrec_off = json.loads((ws_off / "quality-receipt.json").read_text(encoding="utf-8"))
            qrep_off = json.loads((ws_off / "quality-report.json").read_text(encoding="utf-8"))
            tiers_off = {
                "manifest": man_off["assurance_tier"],
                "manifest_receipt": man_off["quality_receipt"]["assurance_tier"],
                "quality_receipt_file": qrec_off["assurance_tier"],
                "quality_report_file": qrep_off["assurance_tier"],
                "return_quality": fin_off["quality"]["assurance_tier"],
                "return_receipt": fin_off["quality_receipt"]["assurance_tier"],
            }
            self.assertEqual(set(tiers_off.values()), {"limited"}, tiers_off)

            # 2) Online (non-provisional) evidence-backed workspace -> all 6 surfaces agree on evaluated tier
            fixture_src = ROOT / "tests" / "fixtures" / "schema-2.0-valid"
            ws_on = root / "ws-on"
            shutil.copytree(fixture_src, ws_on)
            fin_on = finalize_workspace(ws_on, complete=False)
            self.assertTrue(fin_on["ok"], fin_on)
            man_on = json.loads((ws_on / "simulation-manifest.json").read_text(encoding="utf-8"))
            qrec_on = json.loads((ws_on / "quality-receipt.json").read_text(encoding="utf-8"))
            qrep_on = json.loads((ws_on / "quality-report.json").read_text(encoding="utf-8"))
            tiers_on = {
                "manifest": man_on["assurance_tier"],
                "manifest_receipt": man_on["quality_receipt"]["assurance_tier"],
                "quality_receipt_file": qrec_on["assurance_tier"],
                "quality_report_file": qrep_on["assurance_tier"],
                "return_quality": fin_on["quality"]["assurance_tier"],
                "return_receipt": fin_on["quality_receipt"]["assurance_tier"],
            }
            self.assertEqual(len(set(tiers_on.values())), 1, tiers_on)

    # ------------------------------------------------------------------
    # Real CLI invocations (positive & negative)
    # ------------------------------------------------------------------
    def test_real_cli_finalize_and_validate_positive_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_ok = _build_offline_assumption_workspace(root / "ws-cli-ok")

            # Positive CLI finalize --complete --json
            p_fin = _run_cli("finalize_simulation.py", ["--workspace", str(ws_ok), "--complete", "--json"])
            self.assertEqual(p_fin.returncode, 0, p_fin.stdout + p_fin.stderr)
            fin_payload = json.loads(p_fin.stdout)
            self.assertTrue(fin_payload["ok"])

            # Positive CLI validate --mode final --require-report --json
            p_val = _run_cli(
                "validate_simulation_artifacts.py",
                ["--workspace", str(ws_ok), "--mode", "final", "--require-report", "--json"],
            )
            self.assertEqual(p_val.returncode, 0, p_val.stdout + p_val.stderr)
            val_payload = json.loads(p_val.stdout)
            self.assertEqual(val_payload["status"], "pass")

            # Negative CLI finalize --complete --json (missing REPORT.md)
            ws_bad = _build_offline_assumption_workspace(root / "ws-cli-bad")
            (ws_bad / "REPORT.md").unlink()
            p_fin_bad = _run_cli("finalize_simulation.py", ["--workspace", str(ws_bad), "--complete", "--json"])
            self.assertNotEqual(p_fin_bad.returncode, 0)
            bad_fin_payload = json.loads(p_fin_bad.stdout)
            self.assertFalse(bad_fin_payload["ok"])
            self.assertIn("MISSING_ARTIFACT", bad_fin_payload.get("validation", {}).get("error_codes", []))

            # Negative CLI validate --mode final --require-report --json
            p_val_bad = _run_cli(
                "validate_simulation_artifacts.py",
                ["--workspace", str(ws_bad), "--mode", "final", "--require-report", "--json"],
            )
            self.assertNotEqual(p_val_bad.returncode, 0)
            bad_val_payload = json.loads(p_val_bad.stdout)
            self.assertEqual(bad_val_payload["status"], "fail")

    # ------------------------------------------------------------------
    # W2 Regressions: Bug 1, Bug 2, Bug 3, and default finalize audit
    # ------------------------------------------------------------------
    def test_w2_01_branch_unrelated_evidence_rejected_and_gt4_edge_reorder_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1) Mixed workspace: edge uses evidence:bound; evidence:unrelated is genuine unused row
            ws = _build_offline_assumption_workspace(root / "ws-mixed-br")
            _write_evidence_csv(ws / "evidence-map.csv", [{"evidence_id": "evidence:bound"}, {"evidence_id": "evidence:unrelated"}])
            nodes = json.loads((ws / "nodes.json").read_text(encoding="utf-8"))
            nodes[0]["status"] = "fact"
            nodes[0]["evidence_ids"] = ["evidence:bound"]
            nodes[0].pop("assumption_ref", None)
            (ws / "nodes.json").write_text(json.dumps(nodes, indent=2), encoding="utf-8")
            edges = json.loads((ws / "edges.json").read_text(encoding="utf-8"))
            edges[0]["evidence"] = ["evidence:bound"]
            (ws / "edges.json").write_text(json.dumps(edges, indent=2), encoding="utf-8")
            _rebuild_numerical_artifacts(ws)

            bl_path = ws / "branch-ledger.json"
            bl = json.loads(bl_path.read_text(encoding="utf-8"))
            self.assertEqual(bl["branches"][0]["evidence_ids"], ["evidence:bound"])

            # Tamper branch.evidence_ids to genuine unused row -> MUST fail draft, finalize, and final
            bl["branches"][0]["evidence_ids"] = ["evidence:unrelated"]
            bl_path.write_text(json.dumps(bl, indent=2), encoding="utf-8")
            v_draft = validate_workspace(ws, mode="draft")
            self.assertEqual(v_draft["status"], "fail")
            self.assertIn("FACT_PROVENANCE", v_draft.get("error_codes", []))
            fin_bad = finalize_workspace(ws, complete=True)
            self.assertFalse(fin_bad["ok"])
            v_fin_bad = validate_workspace(ws, mode="final", require_report=True)
            self.assertEqual(v_fin_bad["status"], "fail")
            self.assertIn("FACT_PROVENANCE", v_fin_bad.get("error_codes", []))

            # Restore exact bound evidence, then tamper trace_hash -> MUST fail STALE_ARTIFACT
            bl["branches"][0]["evidence_ids"] = ["evidence:bound"]
            bl["branches"][0]["trace_hash"] = "f" * 64
            bl_path.write_text(json.dumps(bl, indent=2), encoding="utf-8")
            v_bad_th = validate_workspace(ws, mode="draft")
            self.assertEqual(v_bad_th["status"], "fail")
            self.assertIn("STALE_ARTIFACT", v_bad_th.get("error_codes", []))

            # 2) >4-edge (6-edge) workspace: reordering edges.json MUST NOT alter causal_trace or evidence_ids
            ws6 = root / "ws-6edges"
            nodes6 = [
                {
                    "id": f"factor:n{i}",
                    "role": "exogenous" if i == 0 else "endogenous",
                    "scale": "level",
                    "baseline": 10.0,
                    "status": "fact",
                    "evidence_ids": [f"evidence:e{i}"],
                }
                for i in range(7)
            ]
            edges6 = [
                {
                    "id": f"causal:e{i}",
                    "from": f"factor:n{i}",
                    "to": f"factor:n{i + 1}",
                    "sign": 1,
                    "base_strength": 0.2,
                    "lag_ticks": 0,
                    "evidence": [f"evidence:e{i}"],
                }
                for i in range(6)
            ]
            ev6 = [
                {
                    "evidence_id": f"evidence:e{i}",
                    "claim": f"Synthetic claim {i}",
                    "source": "https://example.org/s",
                    "source_type": "official",
                    "source_tier": "primary",
                    "date": "2025-12-01",
                    "retrieved_at": "2026-01-01T00:00:00Z",
                    "access_method": "http_get",
                    "retrieval_status": "opened",
                    "quote_or_value": "1.0",
                    "confidence": "0.85",
                    "contradiction_status": "no-conflict-found",
                }
                for i in range(7)
            ]
            b6_path = root / "b6.json"
            b6_path.write_text(
                json.dumps(
                    {
                        "evidence_rows": ev6,
                        "nodes": nodes6,
                        "edges": edges6,
                        "interventions": [{"id": "iv:0", "target": "factor:n0", "op": "add", "value": 1.0, "start_tick": 0}],
                    }
                ),
                encoding="utf-8",
            )
            res6 = rp.run_pipeline(workspace=ws6, from_llm_json=b6_path, ticks=3, offline_provisional=True, finalize=False)
            self.assertTrue(res6["ok"], res6)
            br_fwd = json.loads((ws6 / "branch-ledger.json").read_text(encoding="utf-8"))["branches"][0]
            self.assertEqual(len(br_fwd["causal_trace"]), 6)
            self.assertEqual(br_fwd["evidence_ids"], [f"evidence:e{i}" for i in range(6)])

            # Reverse edges.json order and resync -> MUST match identically
            e6_rev = list(reversed(json.loads((ws6 / "edges.json").read_text(encoding="utf-8"))))
            (ws6 / "edges.json").write_text(json.dumps(e6_rev, indent=2), encoding="utf-8")
            rp._sync_branch_ledger_from_run(ws6)
            br_rev = json.loads((ws6 / "branch-ledger.json").read_text(encoding="utf-8"))["branches"][0]
            self.assertEqual(br_rev["causal_trace"], br_fwd["causal_trace"])
            self.assertEqual(br_rev["evidence_ids"], br_fwd["evidence_ids"])

    def test_w2_02_finalize_pre_transaction_evaluate_oserror_rolls_back_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _build_offline_assumption_workspace(Path(td) / "ws-eval-err")
            man_path = ws / "simulation-manifest.json"
            before_bytes = man_path.read_bytes()
            self.assertEqual(json.loads(before_bytes.decode("utf-8"))["status"], "draft")
            self.assertFalse((ws / "validation-receipt.json").exists())
            self.assertFalse((ws / "quality-receipt.json").exists())
            self.assertFalse((ws / "quality-report.json").exists())

            with mock.patch.object(finalize_mod, "evaluate", side_effect=OSError("injected evaluate OSError")):
                res = finalize_workspace(ws, complete=True)

            self.assertFalse(res["ok"])
            self.assertEqual(res.get("exit_code"), 3)
            self.assertFalse(res.get("finalized"))
            self.assertTrue(res.get("rolled_back"))
            self.assertEqual(man_path.read_bytes(), before_bytes)
            self.assertEqual(json.loads(man_path.read_text(encoding="utf-8"))["status"], "draft")
            self.assertFalse((ws / "validation-receipt.json").exists())
            self.assertFalse((ws / "quality-receipt.json").exists())
            self.assertFalse((ws / "quality-report.json").exists())

    def test_w2_03_contradictory_checkpoint_audit_and_fabricated_reason_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _build_offline_assumption_workspace(Path(td) / "ws-cp-contradict")
            fin0 = finalize_workspace(ws, complete=True)
            self.assertTrue(fin0["ok"], fin0)
            for f in ("validation-receipt.json", "quality-receipt.json"):
                (ws / f).unlink(missing_ok=True)
            man_path = ws / "simulation-manifest.json"
            man = json.loads(man_path.read_text(encoding="utf-8"))
            man.pop("finalization", None)
            man.pop("validation_receipt", None)
            man.pop("quality_receipt", None)

            # Case 1: graph_built=True paired with contradictory not_applicable audit + fabricated reason
            man["execution"]["checkpoints"]["graph_built"] = True
            man["execution"]["checkpoint_audit"]["graph_built"] = {
                "applicable": False,
                "status": "not_applicable",
                "reason": "fabricated_reason",
                "artifacts": [],
            }
            man_path.write_text(json.dumps(man, indent=2), encoding="utf-8")
            v_no_int = validate_workspace(ws, mode="final", require_report=True, verify_integrity=False)
            self.assertEqual(v_no_int["status"], "fail")
            self.assertIn("INCOMPLETE", v_no_int.get("error_codes", []))
            fin_refused = finalize_workspace(ws, complete=False)
            self.assertFalse(fin_refused["ok"])
            self.assertFalse((ws / "validation-receipt.json").exists())

            # Case 2: truly inapplicable checkpoint (human_tracks_completed=False) with fabricated non-canonical reason
            man["execution"]["checkpoint_audit"]["graph_built"] = {
                "applicable": True,
                "status": "verified",
                "reason": "validated causal graph (2 nodes, 1 edges)",
                "artifacts": ["nodes.json", "edges.json"],
            }
            man["execution"]["checkpoint_audit"]["human_tracks_completed"]["reason"] = "self_asserted_excuse"
            man_path.write_text(json.dumps(man, indent=2), encoding="utf-8")
            v_fab = validate_workspace(ws, mode="final", require_report=True, verify_integrity=False)
            self.assertEqual(v_fab["status"], "fail")
            self.assertIn("INCOMPLETE", v_fab.get("error_codes", []))

    def test_w2_default_from_llm_json_finalize_failure_retains_resolution_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws-default-fin"
            bpath = root / "mixed_bad.json"
            bpath.write_text(
                json.dumps(
                    {
                        "evidence_rows": [
                            {
                                "evidence_id": "evidence:real-1",
                                "claim": "Real claim",
                                "source": "https://example.org/real",
                                "source_type": "official",
                                "source_tier": "primary",
                                "date": "2025-12-01",
                                "retrieved_at": "2026-01-01T00:00:00Z",
                                "access_method": "http_get",
                                "retrieval_status": "opened",
                                "quote_or_value": "4.0%",
                                "confidence": "0.85",
                                "contradiction_status": "no-conflict-found",
                            }
                        ],
                        "nodes": [
                            {
                                "id": "factor:rate",
                                "role": "exogenous",
                                "scale": "level",
                                "baseline": 4.0,
                                "status": "fact",
                                "evidence_ids": ["evidence:real-1", "evidence:bogus-999"],
                            },
                            {
                                "id": "factor:gap",
                                "role": "endogenous",
                                "scale": "level",
                                "baseline": 1.0,
                                "status": "inference",
                                "evidence_ids": ["evidence:real-1"],
                            },
                        ],
                        "edges": [
                            {
                                "id": "causal:rate-to-gap",
                                "from": "factor:rate",
                                "to": "factor:gap",
                                "sign": -1,
                                "base_strength": 0.3,
                                "lag_ticks": 1,
                                "evidence": ["evidence:real-1"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            proc = _run_cli("run_pipeline.py", ["--workspace", str(ws), "--from-llm-json", str(bpath), "--ticks", "3"])
            self.assertNotEqual(proc.returncode, 0)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload.get("failed_stage"), "finalize")
            audit = payload.get("resolution_audit") or []
            self.assertTrue(any(a["unresolved_ids"] == ["evidence:bogus-999"] and "UNKNOWN_REF" in a["reason_codes"] for a in audit), payload)

    # ------------------------------------------------------------------
    # W2 v3 Regressions (A01): Canonical representative-trace binding
    # ------------------------------------------------------------------
    def test_w2_v3_unexecuted_p100d_edge_and_evidence_tamper_rejected(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = {
                "evidence_rows": [
                    {
                        "evidence_id": "evidence:bound",
                        "claim": "Rate transmits to housing.",
                        "source": "https://example.org/rate-housing",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "beta=-0.35",
                        "confidence": "0.90",
                        "contradiction_status": "no-conflict-found",
                    },
                    {
                        "evidence_id": "evidence:unrelated",
                        "claim": "Long-delay P100D channel.",
                        "source": "https://example.org/long-delay",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "lag=P100D",
                        "confidence": "0.85",
                        "contradiction_status": "no-conflict-found",
                    },
                ],
                "nodes": [
                    {
                        "id": "factor:rate",
                        "role": "exogenous",
                        "scale": "level",
                        "baseline": 4.0,
                        "status": "fact",
                        "evidence_ids": ["evidence:bound"],
                    },
                    {
                        "id": "factor:housing",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 100.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:bound"],
                    },
                    {
                        "id": "factor:long-term",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 50.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:unrelated"],
                    },
                ],
                "edges": [
                    {
                        "id": "causal:rate-to-housing",
                        "from": "factor:rate",
                        "to": "factor:housing",
                        "sign": -1,
                        "base_strength": 0.35,
                        "lag_ticks": 0,
                        "evidence": ["evidence:bound"],
                    },
                    {
                        "id": "causal:rate-to-long-term",
                        "from": "factor:rate",
                        "to": "factor:long-term",
                        "sign": -1,
                        "base_strength": 0.25,
                        "lag_duration": "P100D",
                        "lag_unit": "days",
                        "lag_conversion_policy": "exact_calendar_ratio",
                        "lag_ticks": 100,
                        "evidence": ["evidence:unrelated"],
                    },
                ],
                "interventions": [
                    {"id": "iv:hike", "target": "factor:rate", "op": "add", "value": 0.5, "start_tick": 0}
                ],
            }
            bpath = root / "bundle_p100d.json"
            bpath.write_text(json.dumps(bundle), encoding="utf-8")
            base_ws = root / "ws-base"
            proc_pipe = _run_cli(
                "run_pipeline.py",
                [
                    "--workspace", str(base_ws),
                    "--from-llm-json", str(bpath),
                    "--mode", "deterministic",
                    "--ticks", "3",
                    "--timestep", "P1D",
                    "--horizon", "P10D",
                    "--no-finalize",
                ],
            )
            self.assertEqual(proc_pipe.returncode, 0, proc_pipe.stdout + proc_pipe.stderr)

            trace_doc = json.loads((base_ws / "execution-trace.json").read_text(encoding="utf-8"))
            self.assertEqual(trace_doc["run_id"], "run:0")
            self.assertEqual(trace_doc["total_samples"], 1)
            self.assertEqual(len(trace_doc["steps"]), 3)
            self.assertEqual({s["edge_id"] for s in trace_doc["steps"]}, {"causal:rate-to-housing"})

            bl_gen = json.loads((base_ws / "branch-ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(bl_gen["branches"][0]["causal_trace"], ["causal:rate-to-housing"])
            self.assertEqual(bl_gen["branches"][0]["evidence_ids"], ["evidence:bound"])

            # Positive control: unchanged branch passes draft -> real finalize --complete -> final
            pos_ws = root / "ws-pos"
            shutil.copytree(base_ws, pos_ws)
            self.assertEqual(validate_workspace(pos_ws, mode="draft")["status"], "pass")
            p_fin_pos = _run_cli("finalize_simulation.py", ["--workspace", str(pos_ws), "--complete", "--json"])
            self.assertEqual(p_fin_pos.returncode, 0, p_fin_pos.stdout + p_fin_pos.stderr)
            self.assertTrue(json.loads(p_fin_pos.stdout)["ok"])
            p_val_pos = _run_cli(
                "validate_simulation_artifacts.py",
                ["--workspace", str(pos_ws), "--mode", "final", "--require-report", "--json"],
            )
            self.assertEqual(p_val_pos.returncode, 0, p_val_pos.stdout + p_val_pos.stderr)
            self.assertEqual(json.loads(p_val_pos.stdout)["status"], "pass")

            # Negative mutation: tamper ONLY branch-ledger.json appending unexecuted P100D edge + unrelated evidence
            neg_ws = root / "ws-neg"
            shutil.copytree(base_ws, neg_ws)
            before_hashes = {
                name: hashlib.sha256((neg_ws / name).read_bytes()).hexdigest()
                for name in ("simulation-model.json", "simulation-run.json", "execution-trace.json")
            }
            bl_path = neg_ws / "branch-ledger.json"
            bl_mut = json.loads(bl_path.read_text(encoding="utf-8"))
            bl_mut["branches"][0]["causal_trace"].append("causal:rate-to-long-term")
            bl_mut["branches"][0]["evidence_ids"].append("evidence:unrelated")
            bl_path.write_text(json.dumps(bl_mut, indent=2), encoding="utf-8")
            after_hashes = {
                name: hashlib.sha256((neg_ws / name).read_bytes()).hexdigest()
                for name in ("simulation-model.json", "simulation-run.json", "execution-trace.json")
            }
            self.assertEqual(before_hashes, after_hashes)

            v_draft = validate_workspace(neg_ws, mode="draft")
            self.assertEqual(v_draft["status"], "fail")
            self.assertIn("FACT_PROVENANCE", v_draft.get("error_codes", []))
            ptrs = {i["pointer"] for i in v_draft.get("issues", []) if i.get("code") == "FACT_PROVENANCE"}
            self.assertIn("/branches/0/causal_trace", ptrs)
            self.assertIn("/branches/0/evidence_ids", ptrs)

            p_fin_neg = _run_cli("finalize_simulation.py", ["--workspace", str(neg_ws), "--complete", "--json"])
            self.assertNotEqual(p_fin_neg.returncode, 0)
            fin_neg_payload = json.loads(p_fin_neg.stdout)
            self.assertFalse(fin_neg_payload["ok"])
            self.assertIn("FACT_PROVENANCE", fin_neg_payload.get("validation", {}).get("error_codes", []))

            p_val_neg = _run_cli(
                "validate_simulation_artifacts.py",
                ["--workspace", str(neg_ws), "--mode", "final", "--require-report", "--json"],
            )
            self.assertNotEqual(p_val_neg.returncode, 0)
            self.assertIn("FACT_PROVENANCE", json.loads(p_val_neg.stdout).get("error_codes", []))

            # Negative mutation 2: append ONLY unexecuted edge to causal_trace (evidence_ids untouched)
            bl_mut["branches"][0]["evidence_ids"] = ["evidence:bound"]
            bl_path.write_text(json.dumps(bl_mut, indent=2), encoding="utf-8")
            v_ct_only = validate_workspace(neg_ws, mode="draft")
            self.assertEqual(v_ct_only["status"], "fail")
            ct_ptrs = {i["pointer"] for i in v_ct_only.get("issues", []) if i.get("code") == "FACT_PROVENANCE"}
            self.assertEqual(ct_ptrs, {"/branches/0/causal_trace"})

    def test_w2_v3_zero_delta_delivered_blocked_target_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = {
                "evidence_rows": [
                    {
                        "evidence_id": "evidence:blocked-edge",
                        "claim": "Delayed edge delivered into a do_set blocked target (delta=0).",
                        "source": "https://example.org/blocked-edge",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "beta=0.5",
                        "confidence": "0.90",
                        "contradiction_status": "no-conflict-found",
                    },
                    {
                        "evidence_id": "evidence:never-delivered",
                        "claim": "Long delay P100D never delivered.",
                        "source": "https://example.org/never",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "lag=P100D",
                        "confidence": "0.85",
                        "contradiction_status": "no-conflict-found",
                    },
                ],
                "nodes": [
                    {
                        "id": "factor:driver",
                        "role": "exogenous",
                        "scale": "level",
                        "baseline": 5.0,
                        "status": "fact",
                        "evidence_ids": ["evidence:blocked-edge"],
                    },
                    {
                        "id": "factor:clamped",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 10.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:blocked-edge"],
                    },
                    {
                        "id": "factor:far",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 20.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:never-delivered"],
                    },
                ],
                "edges": [
                    {
                        "id": "causal:driver-to-clamped",
                        "from": "factor:driver",
                        "to": "factor:clamped",
                        "sign": 1,
                        "base_strength": 0.5,
                        "lag_ticks": 1,
                        "evidence": ["evidence:blocked-edge"],
                    },
                    {
                        "id": "causal:driver-to-far",
                        "from": "factor:driver",
                        "to": "factor:far",
                        "sign": 1,
                        "base_strength": 0.3,
                        "lag_duration": "P100D",
                        "lag_unit": "days",
                        "lag_conversion_policy": "exact_calendar_ratio",
                        "lag_ticks": 100,
                        "evidence": ["evidence:never-delivered"],
                    },
                ],
                "interventions": [
                    {
                        "id": "iv:clamp-target",
                        "target": "factor:clamped",
                        "op": "set",
                        "value": 10.0,
                        "start_tick": 0,
                        "end_tick": 6,
                    }
                ],
            }
            bpath = root / "bundle_blocked.json"
            bpath.write_text(json.dumps(bundle), encoding="utf-8")
            ws = root / "ws-blocked"
            proc = _run_cli(
                "run_pipeline.py",
                [
                    "--workspace", str(ws),
                    "--from-llm-json", str(bpath),
                    "--mode", "deterministic",
                    "--ticks", "4",
                    "--timestep", "P1D",
                    "--horizon", "P10D",
                    "--no-finalize",
                ],
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            trace_doc = json.loads((ws / "execution-trace.json").read_text(encoding="utf-8"))
            delivered = [s for s in trace_doc["steps"] if s.get("edge_id") == "causal:driver-to-clamped"]
            self.assertGreater(len(delivered), 0)
            # Confirm all delivered steps had zero delta & do_set (engine.py:2909-2915)
            self.assertTrue(
                all(
                    s["state_transitions"]["delta"] == 0.0
                    and s["state_transitions"]["intervention_type"] == "do_set"
                    for s in delivered
                ),
                delivered,
            )
            bl = json.loads((ws / "branch-ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(bl["branches"][0]["causal_trace"], ["causal:driver-to-clamped"])
            self.assertEqual(bl["branches"][0]["evidence_ids"], ["evidence:blocked-edge"])

            # Positive control passes draft -> finalize --complete -> final
            self.assertEqual(validate_workspace(ws, mode="draft")["status"], "pass")
            fin = finalize_workspace(ws, complete=True)
            self.assertTrue(fin["ok"], fin)
            self.assertEqual(validate_workspace(ws, mode="final", require_report=True)["status"], "pass")

    def test_w2_v3_multi_branch_representative_trace_isolation_and_no_union(self) -> None:
        from aleph.schema import derive_engine_branch_dependencies

        edge_by_id = {
            "causal:e-run0": {"id": "causal:e-run0", "evidence": ["evidence:e0"]},
            "causal:e-run1": {"id": "causal:e-run1", "evidence": ["evidence:e1"]},
            "causal:e-unexec": {"id": "causal:e-unexec", "evidence": ["evidence:e-unexec"]},
        }
        valid_ev = {"evidence:e0", "evidence:e1", "evidence:e-unexec"}
        multi_sample_trace = {
            "run_id": "run:0",
            "total_samples": 2,
            "steps": [
                {"step": 1, "sample_id": 0, "edge_id": "causal:e-run0", "state_transitions": {"delta": 0.0}},
                {"step": 2, "sample_id": 1, "edge_id": "causal:e-run1", "state_transitions": {"delta": 1.2}},
            ],
        }
        # Branch 0 gets ONLY run:0 (including zero-delta), NOT run:1 union
        dep0 = derive_engine_branch_dependencies(
            representative_run="run:0",
            trace_doc=multi_sample_trace,
            trace_rows=multi_sample_trace["steps"],
            edge_by_id=edge_by_id,
            valid_evidence_ids=valid_ev,
        )
        self.assertTrue(dep0["ok"])
        self.assertEqual(dep0["causal_trace"], ["causal:e-run0"])
        self.assertEqual(dep0["evidence_ids"], ["evidence:e0"])

        # Branch 1 gets ONLY run:1, NOT run:0 union
        dep1 = derive_engine_branch_dependencies(
            representative_run="run:1",
            trace_doc=multi_sample_trace,
            trace_rows=multi_sample_trace["steps"],
            edge_by_id=edge_by_id,
            valid_evidence_ids=valid_ev,
        )
        self.assertTrue(dep1["ok"])
        self.assertEqual(dep1["causal_trace"], ["causal:e-run1"])
        self.assertEqual(dep1["evidence_ids"], ["evidence:e1"])

        # Missing representative_run (run:2) with no replay fails closed (never unions run:0|run:1)
        dep_missing = derive_engine_branch_dependencies(
            representative_run="run:2",
            trace_doc=multi_sample_trace,
            trace_rows=multi_sample_trace["steps"],
            edge_by_id=edge_by_id,
            valid_evidence_ids=valid_ev,
        )
        self.assertFalse(dep_missing["ok"])
        self.assertEqual(dep_missing["reason"], "REPRESENTATIVE_TRACE_UNAVAILABLE")

        # End-to-end Monte Carlo multi-branch isolation with stochastic edge existence
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mc_bundle = {
                "evidence_rows": [
                    {
                        "evidence_id": "evidence:core",
                        "claim": "Always-present edge.",
                        "source": "https://example.org/core",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "beta=0.4",
                        "confidence": "0.9",
                        "contradiction_status": "no-conflict-found",
                    },
                    {
                        "evidence_id": "evidence:conditional",
                        "claim": "Stochastically present edge (existence_probability=0.5).",
                        "source": "https://example.org/cond",
                        "source_type": "official",
                        "source_tier": "primary",
                        "date": "2025-12-01",
                        "retrieved_at": "2026-01-01T00:00:00Z",
                        "access_method": "http_get",
                        "retrieval_status": "opened",
                        "quote_or_value": "beta=1.5",
                        "confidence": "0.85",
                        "contradiction_status": "no-conflict-found",
                    },
                ],
                "nodes": [
                    {
                        "id": "factor:src",
                        "role": "exogenous",
                        "scale": "level",
                        "baseline": 10.0,
                        "status": "fact",
                        "evidence_ids": ["evidence:core"],
                    },
                    {
                        "id": "factor:dst",
                        "role": "endogenous",
                        "scale": "level",
                        "baseline": 10.0,
                        "status": "inference",
                        "evidence_ids": ["evidence:core"],
                    },
                ],
                "edges": [
                    {
                        "id": "causal:core-edge",
                        "from": "factor:src",
                        "to": "factor:dst",
                        "sign": 1,
                        "base_strength": 0.4,
                        "lag_ticks": 0,
                        "evidence": ["evidence:core"],
                    },
                    {
                        "id": "causal:cond-edge",
                        "from": "factor:src",
                        "to": "factor:dst",
                        "sign": -1,
                        "base_strength": 1.8,
                        "lag_ticks": 0,
                        "existence_prob": 0.5,
                        "evidence": ["evidence:conditional"],
                    },
                ],
                "interventions": [
                    {"id": "iv:src", "target": "factor:src", "op": "add", "value": 2.0, "start_tick": 0}
                ],
            }
            mc_path = root / "mc_bundle.json"
            mc_path.write_text(json.dumps(mc_bundle), encoding="utf-8")
            ws_mc = root / "ws-mc"
            proc_mc = _run_cli(
                "run_pipeline.py",
                [
                    "--workspace", str(ws_mc),
                    "--from-llm-json", str(mc_path),
                    "--mode", "monte_carlo",
                    "--runs", "12",
                    "--ticks", "3",
                    "--seed", "7",
                    "--no-finalize",
                ],
            )
            self.assertEqual(proc_mc.returncode, 0, proc_mc.stdout + proc_mc.stderr)
            bl_mc_path = ws_mc / "branch-ledger.json"
            bl_mc = json.loads(bl_mc_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(bl_mc["branches"]), 2, bl_mc["branches"])
            # Each branch matches its own representative trace and passes validation
            v_mc_ok = validate_workspace(ws_mc, mode="draft")
            self.assertEqual(v_mc_ok["status"], "pass", v_mc_ok.get("issues"))
            # Verify branches actually differ in executed causal_trace/evidence_ids (no cross-branch union!)
            ct_sets = {tuple(b["causal_trace"]) for b in bl_mc["branches"]}
            ev_sets = {tuple(b["evidence_ids"]) for b in bl_mc["branches"]}
            self.assertGreaterEqual(len(ct_sets), 2, bl_mc["branches"])
            self.assertGreaterEqual(len(ev_sets), 2, bl_mc["branches"])
            # Tamper the branch that only executed core-edge to union in cond-edge + evidence:conditional -> MUST FAIL
            core_only_idx = next(
                i for i, b in enumerate(bl_mc["branches"]) if b["causal_trace"] == ["causal:core-edge"]
            )
            bl_mc["branches"][core_only_idx]["causal_trace"] = ["causal:cond-edge", "causal:core-edge"]
            bl_mc["branches"][core_only_idx]["evidence_ids"] = ["evidence:conditional", "evidence:core"]
            bl_mc_path.write_text(json.dumps(bl_mc, indent=2), encoding="utf-8")
            v_mc_bad = validate_workspace(ws_mc, mode="draft")
            self.assertEqual(v_mc_bad["status"], "fail")
            self.assertIn("FACT_PROVENANCE", v_mc_bad.get("error_codes", []))
            bad_ptrs = {i["pointer"] for i in v_mc_bad.get("issues", []) if i.get("code") == "FACT_PROVENANCE"}
            self.assertIn(f"/branches/{core_only_idx}/causal_trace", bad_ptrs)
            self.assertIn(f"/branches/{core_only_idx}/evidence_ids", bad_ptrs)


if __name__ == "__main__":
    unittest.main()

