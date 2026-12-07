#!/usr/bin/env python3
"""Generate uncertainty-ranked follow-up research queries from sensitivity outputs."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from aleph import EXIT_OK, EXIT_USAGE  # noqa: E402
from aleph.io import load_json_secure, write_json_atomic  # noqa: E402
from aleph.research_feedback import generate_research_feedback  # noqa: E402


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="aleph-feedback-selftest-") as td:
        ws = Path(td) / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            ws / "nodes.json",
            [
                {
                    "id": "factor:rate",
                    "name": "Policy Rate",
                    "type": "factor",
                    "role": "exogenous",
                    "datatype": "continuous",
                    "unit": "%",
                    "baseline": 4.5,
                    "initial_value": 4.5,
                    "bounds": [0, 20],
                    "status": "observation",
                    "mechanism": "Central bank policy benchmark interest rate.",
                    "confidence": 0.9,
                },
                {
                    "id": "factor:cpi",
                    "name": "CPI Inflation",
                    "type": "factor",
                    "role": "endogenous",
                    "datatype": "continuous",
                    "unit": "%",
                    "baseline": 3.2,
                    "initial_value": 3.2,
                    "bounds": [-5, 30],
                    "status": "assumption",
                    "mechanism": "Headline consumer price inflation responding to monetary tightening.",
                    "confidence": 0.4,
                },
            ],
        )
        write_json_atomic(
            ws / "edges.json",
            [
                {
                    "id": "causal:rate-to-cpi",
                    "from": "factor:rate",
                    "to": "factor:cpi",
                    "relation": "decreases",
                    "sign": -1,
                    "base_strength": 0.4,
                    "evidence_confidence": 0.35,
                    "confidence": 0.35,
                    "mechanism": "Higher policy rates cool aggregate demand and slow inflation with monetary transmission lags.",
                    "lag_ticks": 1,
                    "lag_distribution": "fixed",
                    "status": "admitted",
                    "transform": "linear",
                }
            ],
        )
        out = generate_research_feedback(ws, top_k=3)
        if not out.get("top_uncertainties") or out.get("schema_version") != "aleph.research-feedback/v1":
            print("FAIL: empty feedback output", file=sys.stderr)
            return 1
        print(json.dumps({"self_test": "ok", "top_count": len(out["top_uncertainties"])}, indent=2))
        return 0


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="Rank causal uncertainties and emit targeted D-Research queries."
    )
    parser.add_argument("--workspace", help="Simulation workspace directory")
    parser.add_argument("--sensitivity", type=Path, default=None, help="Optional sensitivity report JSON")
    parser.add_argument("--out", type=Path, default=None, help="Output research-feedback.json path")
    parser.add_argument("--top-k", type=int, default=5, help="Number of uncertainties to return")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return _self_test()
    if not args.workspace:
        print("ERROR: --workspace is required unless --self-test is passed", file=sys.stderr)
        return EXIT_USAGE
    ws = Path(args.workspace)
    sens_report: dict[str, Any] | None = None
    if args.sensitivity is not None:
        loaded, issues = load_json_secure(args.sensitivity)
        if issues or not isinstance(loaded, dict):
            print(f"ERROR: invalid sensitivity report: {args.sensitivity}", file=sys.stderr)
            return EXIT_USAGE
        sens_report = loaded
    elif (ws / "sensitivity-report.json").is_file():
        loaded, issues = load_json_secure(ws / "sensitivity-report.json")
        if not issues and isinstance(loaded, dict):
            sens_report = loaded

    payload = generate_research_feedback(
        ws,
        sensitivity_report=sens_report,
        top_k=args.top_k,
        out_path=args.out,
    )
    print(json.dumps(payload, indent=2))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
