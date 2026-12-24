"""Regression for edge provenance on a mixed ledger, via the user CLI."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def snapshot(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


class EdgeIntake(unittest.TestCase):
    def test_missing_edge_no_write(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "model"
            bundle = Path(td) / "input.json"
            bundle.write_text(json.dumps({
                "nodes": [{"id": "factor:" + name, "type": "factor", "name": name,
                           "role": role, "baseline": 1.0, "status": "assumption",
                           "assumption_ref": "assumption:change-point", "evidence_ids": []}
                          for name, role in [("driver", "exogenous"), ("outcome", "endogenous")]],
                "edges": [{"id": "causal:driver-outcome", "from": "factor:driver",
                           "to": "factor:outcome", "sign": 1, "base_strength": 0.2,
                           "lag_ticks": 1, "mechanism": "Driver changes the measured outcome.",
                           "evidence": [], "status": "candidate"}],
                "evidence_rows": [{"evidence_id": "evidence:unrelated", "claim": "Unrelated fact."}]
            }), encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPTS / "init_simulation_workspace.py"),
                            "--workspace", str(workspace), "--change-point", "Model intake test",
                            "--time", "2026-01-01", "--observation-cutoff", "2026-01-01",
                            "--horizon", "P4D", "--timestep", "P1D", "--offline-provisional",
                            "--offline-reason", "Synthetic local fixture"], check=True, capture_output=True)
            before = snapshot(workspace)
            for flags in ([], ["--no-finalize"]):
                with self.subTest(flags=flags):
                    result = subprocess.run([sys.executable, str(SCRIPTS / "run_pipeline.py"),
                                             "--workspace", str(workspace), "--from-llm-json",
                                             str(bundle), "--offline-provisional", "--json", *flags],
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    obj = json.loads(result.stdout)
                    self.assertFalse(obj["ok"])
                    self.assertFalse(obj["finalized"])
                    self.assertEqual([(x["code"], x["pointer"], x["actual"]) for x in obj["issues"]],
                                     [("MISSING_FIELD", "/edges/0/evidence", [])])
                    self.assertEqual(snapshot(workspace), before)
                    for missing in ("quality-receipt.json", "validation-receipt.json", "REPORT.md"):
                        self.assertFalse((workspace / missing).exists())
