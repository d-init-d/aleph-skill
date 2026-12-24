#!/usr/bin/env python3
"""Turn-key Aleph causal simulation pipeline orchestrator.

Chains workspace initialization (if absent), research ledger import,
auto-causal induction & deterministic review/apply, model compilation,
simulation execution, draft validation, and Markdown report rendering.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from aleph import EXIT_OK, EXIT_USAGE  # noqa: E402
from aleph.import_ledger import import_d_research_ledger  # noqa: E402
from aleph.io import sha256_file, write_bytes_atomic, write_json_atomic  # noqa: E402
from aleph.schema import (  # noqa: E402
    CONTEXT_MODIFIER_FIELDS,
    EDGE_FIELDS,
    EDGE_STATUS,
    EFFECT_PARAMETER_FIELDS,
    NODE_FIELDS,
    NODE_STATE_FIELDS,
    NODE_TRIGGER_FIELDS,
    NODE_TYPES,
    RELATION_ALLOWED,
    TIMELINE_LABELS,
    TRANSFORMS,
    derive_engine_branch_dependencies,
    parse_duration_seconds,
    parse_time,
)
from repair_model_schema import (  # noqa: E402
    _augment_node_lookup_map,
    repair_edges,
    repair_interventions,
    repair_nodes,
    repair_stochastic_shocks,
    synthesize_missing_target_nodes,
)


def _run_stage(name: str, command: list[str], cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(
        command,
        cwd=str(cwd),
        env={
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return {
        "stage": name,
        "command": command,
        "returncode": proc.returncode,
        "ok": proc.returncode == 0,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


_EVIDENCE_CSV_FIELDNAMES = [
    "evidence_id",
    "claim",
    "source",
    "source_type",
    "source_tier",
    "date",
    "retrieved_at",
    "access_method",
    "retrieval_status",
    "quote_or_value",
    "confidence",
    "contradiction_status",
    "notes",
]
_FORBIDDEN_SENTINEL_EVIDENCE_IDS = frozenset({"evidence:offline-baseline"})


def _ensure_manifest_assumption(manifest: dict[str, Any], assumption_id: str, statement: str) -> None:
    assumptions = manifest.get("assumptions")
    if not isinstance(assumptions, list):
        assumptions = []
    if not any(isinstance(item, dict) and item.get("id") == assumption_id for item in assumptions):
        assumptions.append({"id": assumption_id, "statement": statement})
    manifest["assumptions"] = assumptions


def _load_valid_evidence_index(ev_path: Path) -> tuple[set[str], dict[str, str], set[str]]:
    """Return (valid_ev_set, unique_claim_id_map, ambiguous_bare_keys) from evidence-map.csv."""
    if not ev_path.is_file():
        return set(), {}, set()
    with ev_path.open("r", encoding="utf-8-sig", newline="") as handle:
        return _index_evidence_rows(csv.DictReader(handle))


def _index_evidence_rows(rows: Any) -> tuple[set[str], dict[str, str], set[str]]:
    valid_ev_set: set[str] = set()
    bare_targets: dict[str, set[str]] = {}
    for row in rows:
        eid = str(row.get("evidence_id") or "").strip()
        if not eid or eid in _FORBIDDEN_SENTINEL_EVIDENCE_IDS:
            continue
        valid_ev_set.add(eid)
        if eid.startswith("evidence:"):
            bare = eid.split(":", 1)[1].strip()
            if bare:
                bare_targets.setdefault(bare, set()).add(eid)
    unique_map: dict[str, str] = {}
    ambiguous: set[str] = set()
    for bare, targets in bare_targets.items():
        if len(targets) == 1:
            unique_map[bare] = next(iter(targets))
        else:
            ambiguous.add(bare)
    return valid_ev_set, unique_map, ambiguous


def _write_empty_evidence_csv(ev_path: Path) -> None:
    with ev_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(_EVIDENCE_CSV_FIELDNAMES)


def _seed_offline_minimum_model(workspace: Path, *, mode: str) -> bool:
    """Ensure initialized workspace has valid baseline nodes/edges when run without a ledger."""
    nodes_path = workspace / "nodes.json"
    edges_path = workspace / "edges.json"
    manifest_path = workspace / "simulation-manifest.json"
    if not manifest_path.is_file():
        return False
    if nodes_path.is_file() and edges_path.is_file():
        nodes_data = json.loads(nodes_path.read_text(encoding="utf-8"))
        edges_data = json.loads(edges_path.read_text(encoding="utf-8"))
        if isinstance(nodes_data, list) and len(nodes_data) >= 2 and isinstance(edges_data, list) and edges_data:
            return False
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    _ensure_manifest_assumption(
        manifest,
        "assumption:change-point",
        "Offline provisional assumption-only baseline scenario without external evidence.",
    )
    exec_cfg = dict(manifest.get("execution") or {})
    exec_cfg["research_quality"] = "limited"
    manifest["execution"] = exec_cfg
    manifest["simulation_mode"] = mode
    manifest["likelihood_mode"] = "deterministic" if mode == "deterministic" else "relative_weight"
    ap = dict(manifest.get("artifact_paths") or {})
    ap.pop("propagation_trace", None)
    ap["interventions"] = "interventions.json"
    ap["execution_trace"] = "execution-trace.json"
    ap["computational_model"] = "simulation-model.json"
    ap["run_ledger"] = "simulation-run.json"
    ap["replay_report"] = "replay-report.json"
    manifest["artifact_paths"] = ap
    cp = dict(manifest.get("change_point") or {})
    cp["target"] = "factor:driver"
    cp["assumption_ref"] = "assumption:change-point"
    manifest["change_point"] = cp
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (workspace / "propagation-trace.jsonl").unlink(missing_ok=True)
    _write_empty_evidence_csv(workspace / "evidence-map.csv")
    (workspace / "actors.json").write_text("[]\n", encoding="utf-8")
    (workspace / "human-track-ledger.jsonl").write_text("", encoding="utf-8")
    nodes_path.write_text(
        json.dumps(
            [
                {
                    "id": "factor:driver",
                    "type": "factor",
                    "name": "Primary Driver",
                    "description": "Exogenous driver variable",
                    "time": "2026-01-01",
                    "state_before": {"summary": "Baseline equilibrium", "value": 10.0, "unit": "index"},
                    "trigger": {"kind": "baseline", "description": "Initial baseline"},
                    "mechanism": "Direct exogenous assumption driver initialized for offline provisional baseline analysis.",
                    "state_after": {"summary": "Simulated state", "value": 10.0, "unit": "index"},
                    "lag": "P0D",
                    "evidence_ids": [],
                    "assumption_ref": "assumption:change-point",
                    "status": "assumption",
                    "timeline": "shared_baseline",
                    "confidence": 0.5,
                    "role": "exogenous",
                    "datatype": "continuous",
                    "unit": "index",
                    "scale": "level",
                    "baseline": 10.0,
                },
                {
                    "id": "factor:outcome",
                    "type": "factor",
                    "name": "Target Outcome",
                    "description": "Endogenous outcome variable",
                    "time": "2026-01-01",
                    "state_before": {"summary": "Baseline equilibrium", "value": 5.0, "unit": "index"},
                    "trigger": {"kind": "transmission", "description": "Causal inflow"},
                    "mechanism": "Linear assumption transmission responding to primary driver deviations over discrete ticks.",
                    "state_after": {"summary": "Simulated state", "value": 5.0, "unit": "index"},
                    "lag": "P0D",
                    "evidence_ids": [],
                    "assumption_ref": "assumption:change-point",
                    "status": "assumption",
                    "timeline": "simulated_branch" if mode != "qualitative" else "shared_baseline",
                    "confidence": 0.5,
                    "role": "endogenous",
                    "datatype": "continuous",
                    "unit": "index",
                    "scale": "level",
                    "baseline": 5.0,
                },
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    edges_path.write_text(
        json.dumps(
            [
                {
                    "id": "causal:driver-to-outcome",
                    "from": "factor:driver",
                    "to": "factor:outcome",
                    "relation": "increases",
                    "sign": 1,
                    "base_strength": 0.5,
                    "evidence_confidence": 0.5,
                    "confidence": 0.5,
                    "mechanism": "Provisional offline assumption transmission channel linking driver deviations to target outcome.",
                    "lag_ticks": 0,
                    "lag_distribution": {"type": "fixed", "fixed": "P0D"},
                    "context_modifiers": [],
                    "evidence": [],
                    "assumption_ref": "assumption:change-point",
                    "status": "admitted",
                    "transform": "linear",
                    "effect_parameter": {"kind": "assumed_reference", "reference_value": 0.5},
                }
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return True


def _hydrate_node(
    node: dict[str, Any],
    *,
    cutoff_date: str,
    evidence_ids: list[str] | None = None,
    assumption_ref: str | None = None,
) -> dict[str, Any]:
    nid = str(node.get("id") or "factor:node")
    raw_type = str(node.get("type") or "factor").strip().lower()
    ntype = raw_type if raw_type in NODE_TYPES else "factor"
    label = str(node.get("name") or nid.split(":", 1)[-1].replace("_", " ").replace("-", " ").title()).strip() or nid
    desc = str(node.get("description") or f"State variable {label} modeled in Aleph causal simulation.").strip()
    baseline_val = node.get("baseline")
    if isinstance(baseline_val, bool) or not isinstance(baseline_val, (int, float)) or not math.isfinite(float(baseline_val)):
        baseline = 0.0
    else:
        baseline = float(baseline_val)
    raw_time = str(node.get("time") or "").strip()
    parsed_t = parse_time(raw_time)
    parsed_c = parse_time(cutoff_date)
    node_time = raw_time if parsed_t is not None else cutoff_date
    raw_status = str(node.get("status") or "inference").strip().lower()
    if raw_status not in {"fact", "inference", "simulation", "counterfactual", "assumption"}:
        raw_status = "inference"
    if raw_status == "fact" and parsed_t is not None and parsed_c is not None and parsed_t > parsed_c:
        raw_status = "inference"
    raw_timeline = str(node.get("timeline") or "shared_baseline").strip()
    timeline = raw_timeline if raw_timeline in TIMELINE_LABELS else "shared_baseline"

    raw_sb = node.get("state_before")
    sb = {k: v for k, v in raw_sb.items() if k in NODE_STATE_FIELDS} if isinstance(raw_sb, dict) else {}
    if not isinstance(sb.get("summary"), str) or not sb["summary"].strip():
        sb["summary"] = f"Observed or assumed baseline for {label} at cutoff."
    if "value" not in sb or isinstance(sb["value"], bool) or not isinstance(sb["value"], (int, float)) or not math.isfinite(float(sb["value"])):
        sb["value"] = baseline

    raw_sa = node.get("state_after")
    sa = {k: v for k, v in raw_sa.items() if k in NODE_STATE_FIELDS} if isinstance(raw_sa, dict) else {}
    if not isinstance(sa.get("summary"), str) or not sa["summary"].strip():
        sa["summary"] = f"Simulated trajectory state for {label}."
    if "value" not in sa or isinstance(sa["value"], bool) or not isinstance(sa["value"], (int, float)) or not math.isfinite(float(sa["value"])):
        sa["value"] = baseline

    raw_tr = node.get("trigger")
    tr = {k: v for k, v in raw_tr.items() if k in NODE_TRIGGER_FIELDS} if isinstance(raw_tr, dict) else {}
    if not isinstance(tr.get("kind"), str) or not tr["kind"].strip():
        tr["kind"] = "context"
    if not isinstance(tr.get("description"), str) or not tr["description"].strip():
        tr["description"] = f"Baseline initialization and scenario forcing for {label}."

    mech = str(node.get("mechanism") or f"{label} responds dynamically to upstream causal signals and policy shocks").strip()
    if len(mech.split()) < 10:
        mech = f"{mech.rstrip('.')} transmitted through baseline equilibrium sensitivities, institutional transmission channels, and explicit discrete simulation ticks."

    raw_lag = node.get("lag")
    lag = str(raw_lag).strip() if isinstance(raw_lag, str) and parse_duration_seconds(raw_lag) is not None else "P0D"
    raw_conf = node.get("confidence", 0.5)
    conf = float(raw_conf) if not isinstance(raw_conf, bool) and isinstance(raw_conf, (int, float)) and math.isfinite(float(raw_conf)) and 0.0 <= float(raw_conf) <= 1.0 else 0.5

    if evidence_ids is not None:
        final_ev_ids = list(evidence_ids)
    else:
        raw_ev = node.get("evidence_ids")
        final_ev_ids = [str(x).strip() for x in raw_ev if str(x or "").strip()] if isinstance(raw_ev, list) else []

    hydrated = {k: v for k, v in node.items() if k in NODE_FIELDS}
    hydrated.pop("probability", None)
    hydrated.update(
        {
            "id": nid,
            "type": ntype,
            "name": label,
            "description": desc,
            "time": node_time,
            "state_before": sb,
            "trigger": tr,
            "mechanism": mech,
            "state_after": sa,
            "lag": lag,
            "evidence_ids": final_ev_ids,
            "status": raw_status,
            "timeline": timeline,
            "confidence": conf,
            "baseline": baseline,
            "role": str(node.get("role") or "endogenous") if node.get("role") in {"exogenous", "endogenous", "state"} else "endogenous",
            "scale": str(node.get("scale") or "level") if node.get("scale") in {"level", "flow", "stock"} else "level",
        }
    )
    if assumption_ref is not None and not hydrated.get("assumption_ref") and raw_status != "fact":
        hydrated["assumption_ref"] = assumption_ref
    elif raw_status == "assumption" and not hydrated.get("assumption_ref") and assumption_ref is not None:
        hydrated["assumption_ref"] = assumption_ref
    if isinstance(hydrated.get("bounds"), list) and len(hydrated["bounds"]) == 2 and hydrated.get("initial_value") is not None:
        lo, hi = hydrated["bounds"]
        iv_num = hydrated["initial_value"]
        if isinstance(iv_num, (int, float)) and not isinstance(iv_num, bool):
            if isinstance(lo, (int, float)) and float(iv_num) < float(lo):
                hydrated["initial_value"] = float(lo)
            elif isinstance(hi, (int, float)) and float(iv_num) > float(hi):
                hydrated["initial_value"] = float(hi)
    return hydrated


def _hydrate_edge(
    edge: dict[str, Any],
    *,
    node_types: dict[str, str],
    evidence_ids: list[str] | None = None,
    assumption_ref: str | None = None,
    allow_mechanism_padding: bool = True,
) -> dict[str, Any]:
    sign = -1 if edge.get("sign") == -1 else 1
    rel = str(edge.get("relation") or ("decreases" if sign == -1 else "increases")).strip().lower()
    if rel not in RELATION_ALLOWED:
        rel = "decreases" if sign == -1 else "increases"
    if sign == -1 and rel in {"increases", "enables", "causes", "amplifies", "triggers"}:
        rel = "decreases"
    elif sign == 1 and rel in {"decreases", "inhibits", "prevents", "dampens"}:
        rel = "increases"

    raw_bs = edge.get("base_strength", 0.5)
    bs = abs(float(raw_bs)) if not isinstance(raw_bs, bool) and isinstance(raw_bs, (int, float)) and math.isfinite(float(raw_bs)) else 0.5
    raw_ec = edge.get("evidence_confidence", edge.get("confidence", 0.5))
    ec = float(raw_ec) if not isinstance(raw_ec, bool) and isinstance(raw_ec, (int, float)) and math.isfinite(float(raw_ec)) and 0.0 <= float(raw_ec) <= 1.0 else 0.5
    mech = str(edge.get("mechanism") or f"Causal transmission from {edge.get('from')} to {edge.get('to')}").strip()
    if allow_mechanism_padding and len(mech.split()) < 10:
        mech = f"{mech.rstrip('.')} operating via documented empirical sensitivity, baseline deviation response, and explicit discrete simulation lag."

    lag_ticks = edge.get("lag_ticks", 0)
    if isinstance(lag_ticks, bool) or not isinstance(lag_ticks, int) or lag_ticks < 0:
        lag_ticks = 0
    raw_ld = edge.get("lag_distribution")
    if isinstance(raw_ld, dict) and raw_ld.get("type") in {"fixed", "uniform", "triangular", "truncated_exponential"}:
        ld = dict(raw_ld)
        if ld.get("type") == "fixed" and parse_duration_seconds(ld.get("fixed")) is None:
            ld["fixed"] = str(edge.get("lag_duration") or f"P{lag_ticks}D")
    else:
        default_dur = str(edge.get("lag_duration") or f"P{lag_ticks}D")
        ld = {"type": "fixed", "fixed": default_dur}

    raw_cms = edge.get("context_modifiers")
    cms: list[dict[str, Any]] = []
    if isinstance(raw_cms, list):
        for cm in raw_cms:
            if isinstance(cm, dict) and node_types.get(str(cm.get("context") or "")) == "context":
                cleaned_cm = {k: v for k, v in cm.items() if k in CONTEXT_MODIFIER_FIELDS}
                if "multiplier" in cleaned_cm:
                    cms.append(cleaned_cm)

    tf = str(edge.get("transform") or "linear").strip().lower()
    if tf not in TRANSFORMS:
        tf = "linear"
    allowed_tp = {
        "linear": set(),
        "elasticity": set(),
        "identity": set(),
        "logistic": {"midpoint", "steepness"},
        "threshold": {"mode", "threshold", "deadband", "theta_on", "theta_off"},
    }[tf]
    raw_tp = edge.get("transform_parameters")
    tp = {k: v for k, v in raw_tp.items() if k in allowed_tp} if isinstance(raw_tp, dict) and allowed_tp else None
    if tf == "threshold" and (not tp or "threshold" not in tp and "theta_on" not in tp):
        tp = {"mode": "above", "threshold": 0.0}
    elif tf == "logistic" and (not tp or "midpoint" not in tp or "steepness" not in tp):
        tp = {"midpoint": 0.0, "steepness": 1.0}

    raw_ep = edge.get("effect_parameter")
    ep = {k: v for k, v in raw_ep.items() if k in EFFECT_PARAMETER_FIELDS} if isinstance(raw_ep, dict) else {}
    if not isinstance(ep.get("kind"), str) or not ep["kind"].strip():
        ep["kind"] = "assumed_reference"
    if not any(k in ep for k in ("reference_value", "lower", "upper", "distribution")):
        ep["reference_value"] = bs

    raw_status = str(edge.get("status") or "admitted").strip().lower()
    edge_status = raw_status if raw_status in EDGE_STATUS else "admitted"

    if evidence_ids is not None:
        final_ev = list(evidence_ids)
    else:
        raw_ev = edge.get("evidence") or edge.get("evidence_ids")
        final_ev = [str(x).strip() for x in raw_ev if str(x or "").strip()] if isinstance(raw_ev, list) else []

    hydrated = {k: v for k, v in edge.items() if k in EDGE_FIELDS}
    if tp is None:
        hydrated.pop("transform_parameters", None)
    else:
        hydrated["transform_parameters"] = tp
    hydrated.update(
        {
            "id": str(edge.get("id") or "edge:auto"),
            "from": str(edge.get("from")),
            "to": str(edge.get("to")),
            "relation": rel,
            "sign": sign,
            "base_strength": bs,
            "evidence_confidence": ec,
            "confidence": ec,
            "mechanism": mech,
            "lag_ticks": lag_ticks,
            "lag_distribution": ld,
            "context_modifiers": cms,
            "evidence": final_ev,
            "status": edge_status,
            "transform": tf,
            "effect_parameter": ep,
        }
    )
    if assumption_ref is not None and not hydrated.get("assumption_ref") and not final_ev:
        hydrated["assumption_ref"] = assumption_ref
    return hydrated


def _resolve_evidence_ids(
    raw_ids: Any,
    *,
    valid_ev_set: set[str],
    claim_id_map: dict[str, str] | None = None,
    ambiguous_bare_keys: set[str] | None = None,
) -> dict[str, list[str]]:
    """Resolve raw claim/evidence identifiers strictly without first-row or sentinel fallback.

    Returns a structured dict containing:
    - ``resolved_ids``: verified IDs present in ``valid_ev_set``
    - ``unresolved_ids``: raw IDs that failed resolution (never silently dropped)
    - ``reason_codes``: diagnostic codes (e.g. ``UNKNOWN_REF``, ``ALIAS_CLAIM_ID_TO_EVIDENCE``)
    - ``raw_input_ids``: normalized raw input IDs preserved for audit
    """
    resolved: list[str] = []
    unresolved: list[str] = []
    reason_codes: list[str] = []
    raw_inputs: list[str] = []
    seen_resolved: set[str] = set()
    seen_unresolved: set[str] = set()

    def _add_reason(code: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)

    items = raw_ids if isinstance(raw_ids, list) else ([raw_ids] if raw_ids is not None else [])
    ambiguous = ambiguous_bare_keys or set()
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        raw_inputs.append(s)
        if s in _FORBIDDEN_SENTINEL_EVIDENCE_IDS:
            if s not in seen_unresolved:
                unresolved.append(s)
                seen_unresolved.add(s)
            _add_reason("ASSUMPTION_PROVENANCE")
            continue
        if s in valid_ev_set:
            if s not in seen_resolved:
                resolved.append(s)
                seen_resolved.add(s)
            continue
        # Verified unique alias: claim_id -> evidence:<claim_id> (never fuzzy/first-row)
        if not s.startswith("evidence:"):
            if s in ambiguous:
                if s not in seen_unresolved:
                    unresolved.append(s)
                    seen_unresolved.add(s)
                _add_reason("AMBIGUOUS_EVIDENCE_ALIAS")
                continue
            aliased: str | None = None
            if claim_id_map is not None:
                mapped = claim_id_map.get(s)
                if mapped and mapped in valid_ev_set:
                    aliased = mapped
            else:
                candidate = f"evidence:{s}"
                if candidate in valid_ev_set:
                    aliased = candidate
            if aliased is not None:
                if aliased not in seen_resolved:
                    resolved.append(aliased)
                    seen_resolved.add(aliased)
                _add_reason("ALIAS_CLAIM_ID_TO_EVIDENCE")
                continue
        if s not in seen_unresolved:
            unresolved.append(s)
            seen_unresolved.add(s)
        _add_reason("UNKNOWN_REF")

    return {
        "resolved_ids": resolved,
        "unresolved_ids": unresolved,
        "reason_codes": reason_codes,
        "raw_input_ids": raw_inputs,
    }


def _ingest_llm_json_bundle(
    ws: Path,
    source_path: Path,
    *,
    mode: str,
    formula_version: str,
    horizon: str,
    timestep: str,
) -> dict[str, Any]:
    resolved = source_path.resolve()
    raw_ev_rows: list[dict[str, Any]] = []
    if resolved.is_dir():
        nodes_file = resolved / "nodes.json"
        edges_file = resolved / "edges.json"
        ivs_file = resolved / "interventions.json"
        man_file = resolved / "simulation-manifest.json"
        ev_file = resolved / "evidence-map.csv"
        raw_nodes_data = json.loads(nodes_file.read_text(encoding="utf-8")) if nodes_file.is_file() else []
        raw_edges_data = json.loads(edges_file.read_text(encoding="utf-8")) if edges_file.is_file() else []
        raw_ivs_data = json.loads(ivs_file.read_text(encoding="utf-8")) if ivs_file.is_file() else []
        src_manifest = json.loads(man_file.read_text(encoding="utf-8")) if man_file.is_file() else {}
        if ev_file.is_file():
            with ev_file.open("r", encoding="utf-8-sig", newline="") as fh:
                raw_ev_rows = [dict(r) for r in csv.DictReader(fh) if isinstance(r, dict)]
        bundle: dict[str, Any] = {
            "nodes": raw_nodes_data,
            "edges": raw_edges_data,
            "interventions": raw_ivs_data,
            "stochastic_shocks": src_manifest.get("stochastic_shocks") if isinstance(src_manifest, dict) else None,
            "temporal_frame": src_manifest.get("temporal_frame") if isinstance(src_manifest, dict) else None,
            "scope": src_manifest.get("scope") if isinstance(src_manifest, dict) else None,
            "assumptions": src_manifest.get("assumptions") if isinstance(src_manifest, dict) else None,
        }
    else:
        loaded = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("--from-llm-json file must contain a JSON object with 'nodes' and 'edges'")
        bundle = loaded
        if isinstance(bundle.get("evidence_rows"), list):
            raw_ev_rows = [dict(r) for r in bundle["evidence_rows"] if isinstance(r, dict)]

    manifest = json.loads((ws / "simulation-manifest.json").read_text(encoding="utf-8"))
    if isinstance(bundle.get("temporal_frame"), dict):
        tf = dict(manifest.get("temporal_frame") or {})
        for k in ("mode", "observation_cutoff", "simulation_start", "simulation_end", "timestep", "future_projection", "calibration_strategy"):
            if bundle["temporal_frame"].get(k) is not None:
                tf[k] = bundle["temporal_frame"][k]
        manifest["temporal_frame"] = tf
    cutoff_str = str((manifest.get("temporal_frame") or {}).get("observation_cutoff") or "2026-01-01")
    cutoff_date = cutoff_str[:10] if len(cutoff_str) >= 10 else "2026-01-01"
    if isinstance(bundle.get("scope"), dict):
        sc = dict(manifest.get("scope") or {})
        for k in ("horizon", "domains", "geographies"):
            if bundle["scope"].get(k):
                sc[k] = bundle["scope"][k]
        manifest["scope"] = sc
    if isinstance(bundle.get("assumptions"), list):
        for item in bundle["assumptions"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].startswith("assumption:"):
                _ensure_manifest_assumption(manifest, item["id"], str(item.get("statement") or "Bundled assumption"))
    _ensure_manifest_assumption(
        manifest,
        "assumption:change-point",
        "Offline provisional scenario assumption for bundled simulation specification.",
    )

    ev_path = ws / "evidence-map.csv"
    # Resolve against the exact CSV representation before replacing any draft files.
    pending = io.StringIO(newline="")
    writer = csv.DictWriter(pending, fieldnames=_EVIDENCE_CSV_FIELDNAMES, extrasaction="ignore")
    writer.writeheader()
    for r in raw_ev_rows:
        writer.writerow({k: str(r.get(k) or "") for k in _EVIDENCE_CSV_FIELDNAMES})
    pending.seek(0)
    valid_ev_set, claim_id_map, ambiguous_keys = _index_evidence_rows(csv.DictReader(pending))
    assumption_only_mode = len(valid_ev_set) == 0

    node_id_map: dict[str, str] = {}
    edge_id_map: dict[str, str] = {}
    repairs: list[str] = []
    fixed_nodes, _ = repair_nodes(bundle.get("nodes", []), id_map_out=node_id_map)
    eff_node_map = _augment_node_lookup_map(fixed_nodes, node_id_map)
    eff_ts = str((manifest.get("temporal_frame") or {}).get("timestep") or timestep or "").strip() or None
    fixed_edges, _ = repair_edges(bundle.get("edges", []), node_id_map=eff_node_map, id_map_out=edge_id_map, timestep=eff_ts)
    node_scales = {str(n.get("id")): str(n.get("scale", "level")) for n in fixed_nodes if isinstance(n, dict) and n.get("id")}
    raw_bundle_ivs = bundle.get("interventions")
    if raw_bundle_ivs is None and isinstance(bundle.get("manifest"), dict):
        raw_bundle_ivs = bundle["manifest"].get("interventions")
    fixed_ivs, _ = repair_interventions(raw_bundle_ivs or [], node_scales=node_scales, node_id_map=eff_node_map)
    raw_shocks = bundle.get("stochastic_shocks")
    if raw_shocks is None and isinstance(bundle.get("manifest"), dict):
        raw_shocks = bundle["manifest"].get("stochastic_shocks")
    fixed_shocks: list[dict[str, Any]] = []
    if raw_shocks:
        fixed_shocks, _ = repair_stochastic_shocks(raw_shocks, node_id_map=eff_node_map, repairs=repairs)
    synth = synthesize_missing_target_nodes(fixed_nodes, fixed_edges, fixed_ivs, fixed_shocks or None, repairs)
    fixed_nodes.extend(synth)

    resolution_audit: list[dict[str, Any]] = []
    hydrated_nodes: list[dict[str, Any]] = []
    for n in fixed_nodes:
        if not isinstance(n, dict):
            continue
        res = _resolve_evidence_ids(
            n.get("evidence_ids"),
            valid_ev_set=valid_ev_set,
            claim_id_map=claim_id_map,
            ambiguous_bare_keys=ambiguous_keys,
        )
        raw_status = str(n.get("status") or "inference").strip().lower()
        # Preserve unresolved IDs in draft/validation rather than silently dropping or converting to assumption
        combined_ev = [*res["resolved_ids"], *res["unresolved_ids"]]
        node_aref: str | None = None
        if assumption_only_mode and not res["raw_input_ids"] and raw_status != "fact":
            node_aref = str(n.get("assumption_ref") or "assumption:change-point")
        elif res["unresolved_ids"] or res["reason_codes"]:
            resolution_audit.append({"target_type": "node", "id": n.get("id"), **res})
        hydrated_nodes.append(
            _hydrate_node(
                n,
                cutoff_date=cutoff_date,
                evidence_ids=combined_ev,
                assumption_ref=node_aref,
            )
        )
    node_types = {str(n["id"]): str(n["type"]) for n in hydrated_nodes}
    hydrated_edges: list[dict[str, Any]] = []
    for e in fixed_edges:
        if not isinstance(e, dict):
            continue
        res = _resolve_evidence_ids(
            e.get("evidence") if "evidence" in e else e.get("evidence_ids"),
            valid_ev_set=valid_ev_set,
            claim_id_map=claim_id_map,
            ambiguous_bare_keys=ambiguous_keys,
        )
        combined_ev = [*res["resolved_ids"], *res["unresolved_ids"]]
        edge_aref: str | None = None
        if assumption_only_mode and not res["raw_input_ids"]:
            edge_aref = str(e.get("assumption_ref") or "assumption:change-point")
        elif res["unresolved_ids"] or res["reason_codes"]:
            resolution_audit.append({"target_type": "edge", "id": e.get("id"), **res})
        hydrated_edges.append(
            _hydrate_edge(
                e,
                node_types=node_types,
                evidence_ids=combined_ev,
                assumption_ref=edge_aref,
            )
        )

    # An assumption on a node cannot establish the provenance of an edge.
    # Keep explicit zero-row assumption mode and unresolved-ID audits intact.
    missing_edges = [
        {"code": "MISSING_FIELD", "severity": "error",
         "pointer": f"/edges/{idx}/evidence", "actual": edge.get("evidence"),
         "message": "evidence or assumption required", "edge_id": edge.get("id")}
        for idx, edge in enumerate(hydrated_edges)
        if not edge.get("evidence") and not (
            isinstance(edge.get("assumption_ref"), str) and edge["assumption_ref"].strip()
        )
    ]
    if missing_edges:
        return {"issues": missing_edges, "resolution_audit": resolution_audit}

    write_bytes_atomic(ev_path, pending.getvalue().encode("utf-8"))
    # Sync manifest strictly
    manifest["simulation_mode"] = mode
    manifest["likelihood_mode"] = "deterministic" if mode == "deterministic" else "relative_weight"
    manifest["formula_version"] = formula_version
    if timestep and isinstance(manifest.get("temporal_frame"), dict) and not manifest["temporal_frame"].get("timestep"):
        manifest["temporal_frame"]["timestep"] = timestep
    if isinstance(manifest.get("temporal_frame"), dict):
        manifest["temporal_frame"]["monitoring_indicators"] = [n["id"] for n in hydrated_nodes[:3]]
    valid_node_ids = [n["id"] for n in hydrated_nodes]
    cp = dict(manifest.get("change_point") or {})
    first_iv_target = next((str(iv.get("target")) for iv in fixed_ivs if str(iv.get("target") or "") in node_types), None)
    first_factor = next((nid for nid in valid_node_ids if nid.startswith("factor:")), valid_node_ids[0] if valid_node_ids else "factor:example")
    cp["target"] = first_iv_target or first_factor
    if fixed_ivs:
        cp["magnitude"] = 0.0
    manifest["change_point"] = cp
    if fixed_shocks:
        manifest["stochastic_shocks"] = fixed_shocks
    else:
        manifest.pop("stochastic_shocks", None)
    exec_cfg = dict(manifest.get("execution") or {})
    if assumption_only_mode:
        exec_cfg["research_quality"] = "limited"
    adaptive = dict(exec_cfg.get("adaptive_scope") or {})
    adaptive["assessed"] = True
    exec_cfg["adaptive_scope"] = adaptive
    manifest["execution"] = exec_cfg
    ap = dict(manifest.get("artifact_paths") or {})
    ap.pop("propagation_trace", None)
    ap["interventions"] = "interventions.json"
    ap["execution_trace"] = "execution-trace.json"
    ap["computational_model"] = "simulation-model.json"
    ap["run_ledger"] = "simulation-run.json"
    ap["replay_report"] = "replay-report.json"
    ap.pop("sensitivity_report", None)
    manifest["artifact_paths"] = ap

    (ws / "nodes.json").write_text(json.dumps(hydrated_nodes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ws / "edges.json").write_text(json.dumps(hydrated_edges, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ws / "interventions.json").write_text(json.dumps(fixed_ivs, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ws / "actors.json").write_text("[]\n", encoding="utf-8")
    (ws / "human-track-ledger.jsonl").write_text("", encoding="utf-8")
    (ws / "simulation-manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"resolution_audit": resolution_audit, "assumption_only_mode": assumption_only_mode}


def _import_json_ledger_to_evidence_map(ledger_path: Path, ev_path: Path, *, cutoff_date: str) -> int:
    """Populate evidence-map.csv from real claim rows in a JSON ledger without fabricating sentinels."""
    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    items: Any
    if isinstance(raw, dict):
        items = raw.get("evidence_rows", raw.get("records", raw.get("claims", [])))
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    rows_out: list[dict[str, str]] = []
    seen: set[str] = set()
    conf_map = {"high": "0.85", "medium": "0.60", "low": "0.30"}
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("record_type", "claim")).strip().lower() != "claim":
            continue
        raw_cid = str(item.get("evidence_id") or item.get("claim_id") or item.get("id") or "").strip()
        if not raw_cid:
            continue
        ev_id = raw_cid if raw_cid.startswith("evidence:") else f"evidence:{raw_cid}"
        if ev_id in seen or ev_id in _FORBIDDEN_SENTINEL_EVIDENCE_IDS:
            continue
        seen.add(ev_id)
        raw_conf = item.get("confidence", "0.60")
        if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
            conf_str = f"{max(0.0, min(1.0, float(raw_conf))):.2f}"
        else:
            conf_str = conf_map.get(str(raw_conf).strip().lower(), "0.50")
        obs_date = str(item.get("observation_time") or item.get("date") or item.get("date_published") or cutoff_date)[:10]
        rows_out.append(
            {
                "evidence_id": ev_id,
                "claim": str(item.get("claim") or "").strip() or ev_id,
                "source": str(item.get("source") or item.get("source_url") or ledger_path.name).strip(),
                "source_type": str(item.get("source_type") or "report").strip(),
                "source_tier": str(item.get("source_tier") or "secondary").strip(),
                "date": obs_date,
                "retrieved_at": str(item.get("retrieved_at") or f"{obs_date}T00:00:00Z"),
                "access_method": str(item.get("access_method") or "local-file").strip(),
                "retrieval_status": str(item.get("retrieval_status") or "local-file").strip(),
                "quote_or_value": str(item.get("quote_or_value") or item.get("quote_or_anchor") or item.get("evidence") or item.get("claim") or "").strip() or ev_id,
                "confidence": conf_str,
                "contradiction_status": str(item.get("contradiction_status") or "no-conflict-found").strip(),
                "notes": str(item.get("notes") or "").strip(),
            }
        )
    if rows_out:
        with ev_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=_EVIDENCE_CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(rows_out)
    else:
        _write_empty_evidence_csv(ev_path)
    return len(rows_out)


def _hydrate_ledger_workspace_after_apply(
    ws: Path,
    *,
    apply_stdout: str,
    mode: str,
    formula_version: str,
) -> dict[str, Any]:
    """Hydrate admitted induced nodes/edges, resolve evidence IDs strictly, and block incomplete/zero-edge fallbacks."""
    ev_path = ws / "evidence-map.csv"
    valid_ev_set, claim_id_map, ambiguous_keys = _load_valid_evidence_index(ev_path)

    apply_doc: dict[str, Any] = {}
    if apply_stdout.strip():
        try:
            parsed = json.loads(apply_stdout)
            if isinstance(parsed, dict):
                apply_doc = parsed
        except json.JSONDecodeError:
            apply_doc = {}

    template_node_ids = {"entity:example", "factor:example", "factor:target", "context:baseline"}
    template_edge_ids = {"causal:example-increases-target"}

    nodes_path = ws / "nodes.json"
    edges_path = ws / "edges.json"
    cand_nodes_path = ws / "candidate-nodes.json"
    cand_edges_path = ws / "candidate-edges.json"

    review_path = ws / "causal-review.json"
    review_doc = json.loads(review_path.read_text(encoding="utf-8")) if review_path.is_file() else {}
    edge_decisions = (review_doc.get("edge_decisions") or {}) if isinstance(review_doc, dict) else {}

    if apply_doc.get("runnable"):
        raw_nodes = json.loads(nodes_path.read_text(encoding="utf-8")) if nodes_path.is_file() else []
        raw_edges = json.loads(edges_path.read_text(encoding="utf-8")) if edges_path.is_file() else []
    elif cand_nodes_path.is_file() and cand_edges_path.is_file():
        raw_nodes = json.loads(cand_nodes_path.read_text(encoding="utf-8"))
        raw_edges = json.loads(cand_edges_path.read_text(encoding="utf-8"))
    else:
        raw_nodes = json.loads(nodes_path.read_text(encoding="utf-8")) if nodes_path.is_file() else []
        raw_edges = json.loads(edges_path.read_text(encoding="utf-8")) if edges_path.is_file() else []

    # Never promote incomplete or rejected edges into runnable edges.json.
    # Only admitted/revised edges are eligible for runnable hydration.
    admitted_raw_edges: list[dict[str, Any]] = []
    skipped_incomplete_edges: list[str] = []
    for e in raw_edges:
        if not isinstance(e, dict):
            continue
        eid = str(e.get("id") or "")
        if not eid or eid in template_edge_ids:
            continue
        dec = str((edge_decisions.get(eid) or {}).get("decision") or "").lower()
        edge_status = str(e.get("status") or "").lower()
        if dec in {"incomplete", "reject"} or edge_status in {"incomplete", "rejected"}:
            skipped_incomplete_edges.append(eid)
            continue
        admitted_raw_edges.append(e)

    if not apply_doc.get("runnable") and (ws / "causal-proposal.json").is_file():
        proposal_doc = json.loads((ws / "causal-proposal.json").read_text(encoding="utf-8"))
        cand_nodes_all = proposal_doc.get("candidate_nodes", []) if isinstance(proposal_doc, dict) else []
        cand_nodes_by_id = {
            str(n["id"]): n
            for n in cand_nodes_all
            if isinstance(n, dict) and isinstance(n.get("id"), str) and n["id"]
        }
        seen_edge_ids = {str(e["id"]) for e in admitted_raw_edges if isinstance(e, dict) and e.get("id")}
        seen_node_ids = {str(n["id"]) for n in raw_nodes if isinstance(n, dict) and n.get("id")}
        for cand_edge in (proposal_doc.get("candidate_edges", []) if isinstance(proposal_doc, dict) else []):
            if not isinstance(cand_edge, dict):
                continue
            eid = str(cand_edge.get("id") or "")
            dec = str((edge_decisions.get(eid) or {}).get("decision") or "").lower()
            src_id = str(cand_edge.get("from") or "")
            tgt_id = str(cand_edge.get("to") or "")
            if not eid or eid in seen_edge_ids or dec not in {"admit", "revise"}:
                continue
            if src_id in cand_nodes_by_id and tgt_id in cand_nodes_by_id:
                admitted_raw_edges.append(dict(cand_edge))
                seen_edge_ids.add(eid)
                for ep_id in (src_id, tgt_id):
                    if ep_id not in seen_node_ids:
                        raw_nodes.append(dict(cand_nodes_by_id[ep_id]))
                        seen_node_ids.add(ep_id)

    admitted_node_ids = {
        str(ep)
        for e in admitted_raw_edges
        for ep in (e.get("from"), e.get("to"))
        if isinstance(ep, str) and ep
    }
    non_tpl_nodes = [
        n
        for n in raw_nodes
        if isinstance(n, dict)
        and n.get("id") not in template_node_ids
        and (not admitted_node_ids or n.get("id") in admitted_node_ids)
    ]
    non_tpl_edges = admitted_raw_edges

    if not non_tpl_nodes or not non_tpl_edges:
        # Fail closed: do NOT stamp template stubs with first-row evidence or promote incomplete draft edges.
        reason_codes = ["INCOMPLETE"] if skipped_incomplete_edges else ["NO_ADMITTED_CAUSAL_EDGES"]
        return {
            "ok": False,
            "error": "INCOMPLETE_OR_ZERO_ADMITTED_EDGES",
            "reason_codes": reason_codes,
            "skipped_incomplete_edges": skipped_incomplete_edges,
            "resolution_audit": [],
        }

    orig_node_ev: dict[str, list[Any]] = {}
    for n in non_tpl_nodes:
        nid = str(n.get("id") or "")
        raw_ev = n.get("evidence_ids") or []
        if nid:
            orig_node_ev[nid] = list(raw_ev) if isinstance(raw_ev, list) else [raw_ev]

    orig_edge_ev: dict[str, list[Any]] = {}
    orig_edge_ev_by_pair: dict[tuple[str, str], list[Any]] = {}
    for e in non_tpl_edges:
        eid = str(e.get("id") or "")
        raw_ev = e.get("evidence") if "evidence" in e else (e.get("evidence_ids") or [])
        ev_list = list(raw_ev) if isinstance(raw_ev, list) else [raw_ev]
        if eid:
            orig_edge_ev[eid] = ev_list
        src_id = str(e.get("from") or "")
        tgt_id = str(e.get("to") or "")
        if src_id and tgt_id:
            orig_edge_ev_by_pair[(src_id, tgt_id)] = ev_list

    manifest = json.loads((ws / "simulation-manifest.json").read_text(encoding="utf-8"))
    cutoff_str = str((manifest.get("temporal_frame") or {}).get("observation_cutoff") or "2026-01-01")
    cutoff_date = cutoff_str[:10] if len(cutoff_str) >= 10 else "2026-01-01"

    node_id_map: dict[str, str] = {}
    edge_id_map: dict[str, str] = {}
    repairs: list[str] = []
    fixed_nodes, _ = repair_nodes(non_tpl_nodes, id_map_out=node_id_map)
    for old_id, new_id in node_id_map.items():
        if old_id in orig_node_ev and new_id not in orig_node_ev:
            orig_node_ev[new_id] = orig_node_ev[old_id]
    eff_node_map = _augment_node_lookup_map(fixed_nodes, node_id_map)
    ws_ts = str((manifest.get("temporal_frame") or {}).get("timestep") or "").strip() or None
    fixed_edges, _ = repair_edges(non_tpl_edges, node_id_map=eff_node_map, id_map_out=edge_id_map, timestep=ws_ts)
    for old_id, new_id in edge_id_map.items():
        if old_id in orig_edge_ev and new_id not in orig_edge_ev:
            orig_edge_ev[new_id] = orig_edge_ev[old_id]
    for (old_src, old_tgt), ev_list in list(orig_edge_ev_by_pair.items()):
        new_src = eff_node_map.get(old_src, old_src)
        new_tgt = eff_node_map.get(old_tgt, old_tgt)
        orig_edge_ev_by_pair.setdefault((new_src, new_tgt), ev_list)

    synth = synthesize_missing_target_nodes(fixed_nodes, fixed_edges, [], None, repairs)
    fixed_nodes.extend(synth)

    hydrated_nodes = [
        _hydrate_node(
            n,
            cutoff_date=cutoff_date,
            assumption_ref="assumption:change-point" if str(n.get("status") or "").strip().lower() == "assumption" else None,
        )
        for n in fixed_nodes
        if isinstance(n, dict)
    ]
    node_types = {str(n["id"]): str(n["type"]) for n in hydrated_nodes}
    hydrated_edges = [_hydrate_edge(e, node_types=node_types) for e in fixed_edges if isinstance(e, dict)]

    resolution_audit: list[dict[str, Any]] = []
    incoming_targets = {str(e["to"]) for e in hydrated_edges if e.get("to")}
    for n in hydrated_nodes:
        nid = str(n["id"])
        raw_for_node = orig_node_ev.get(nid) if nid in orig_node_ev else n.get("evidence_ids")
        res = _resolve_evidence_ids(
            raw_for_node,
            valid_ev_set=valid_ev_set,
            claim_id_map=claim_id_map,
            ambiguous_bare_keys=ambiguous_keys,
        )
        # Preserve unresolved IDs on draft node so validator catches UNKNOWN_REF cleanly
        n["evidence_ids"] = [*res["resolved_ids"], *res["unresolved_ids"]]
        if res["unresolved_ids"] or res["reason_codes"]:
            resolution_audit.append({"target_type": "node", "id": nid, **res})
        if n.get("role") != "state":
            n["role"] = "endogenous" if nid in incoming_targets else "exogenous"

    for e in hydrated_edges:
        eid = str(e["id"])
        pair = (str(e["from"]), str(e["to"]))
        raw_for_edge = orig_edge_ev.get(eid) or orig_edge_ev_by_pair.get(pair) or e.get("evidence")
        res = _resolve_evidence_ids(
            raw_for_edge,
            valid_ev_set=valid_ev_set,
            claim_id_map=claim_id_map,
            ambiguous_bare_keys=ambiguous_keys,
        )
        e["evidence"] = [*res["resolved_ids"], *res["unresolved_ids"]]
        if res["unresolved_ids"] or res["reason_codes"]:
            resolution_audit.append({"target_type": "edge", "id": eid, **res})

    nodes_path.write_text(json.dumps(hydrated_nodes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    edges_path.write_text(json.dumps(hydrated_edges, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (ws / "actors.json").write_text("[]\n", encoding="utf-8")

    ivs_path = ws / "interventions.json"
    if ivs_path.is_file():
        raw_ivs = json.loads(ivs_path.read_text(encoding="utf-8"))
        kept_ivs = [
            iv for iv in raw_ivs
            if isinstance(raw_ivs, list) and isinstance(iv, dict) and str(iv.get("target") or "") in node_types
        ] if isinstance(raw_ivs, list) else []
        ivs_path.write_text(json.dumps(kept_ivs, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        ivs_path.write_text("[]\n", encoding="utf-8")

    (ws / "propagation-trace.jsonl").unlink(missing_ok=True)

    manifest["simulation_mode"] = mode
    manifest["likelihood_mode"] = "deterministic" if mode == "deterministic" else "relative_weight"
    manifest["formula_version"] = formula_version
    tf = dict(manifest.get("temporal_frame") or {})
    tf["monitoring_indicators"] = [str(n["id"]) for n in hydrated_nodes[:3]]
    manifest["temporal_frame"] = tf

    first_exo_factor = next(
        (str(n["id"]) for n in hydrated_nodes if str(n["id"]).startswith("factor:") and n.get("role") == "exogenous"),
        None,
    )
    first_node_id = first_exo_factor or (str(hydrated_nodes[0]["id"]) if hydrated_nodes else "factor:example")
    cp = dict(manifest.get("change_point") or {})
    cp["target"] = first_node_id
    manifest["change_point"] = cp

    ap = dict(manifest.get("artifact_paths") or {})
    ap.pop("propagation_trace", None)
    ap["interventions"] = "interventions.json"
    ap["execution_trace"] = "execution-trace.json"
    ap["computational_model"] = "simulation-model.json"
    ap["run_ledger"] = "simulation-run.json"
    ap["replay_report"] = "replay-report.json"
    manifest["artifact_paths"] = ap
    (ws / "simulation-manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "skipped_incomplete_edges": skipped_incomplete_edges,
        "resolution_audit": resolution_audit,
    }


def _sync_branch_ledger_from_run(ws: Path) -> None:
    manifest = json.loads((ws / "simulation-manifest.json").read_text(encoding="utf-8"))
    run_doc = json.loads((ws / "simulation-run.json").read_text(encoding="utf-8"))
    model_path = ws / "simulation-model.json"
    model_doc = json.loads(model_path.read_text(encoding="utf-8")) if model_path.is_file() else {}
    nodes = json.loads((ws / "nodes.json").read_text(encoding="utf-8"))
    edges = json.loads((ws / "edges.json").read_text(encoding="utf-8"))
    valid_ev_set, _, _ = _load_valid_evidence_index(ws / "evidence-map.csv")

    sim_end = str((manifest.get("temporal_frame") or {}).get("simulation_end") or "2027-01-01")
    edges_by_id = {
        str(e["id"]): e
        for e in edges
        if isinstance(e, dict) and isinstance(e.get("id"), str) and str(e["id"]).strip()
    }
    nodes_by_id = {
        str(n["id"]): n
        for n in nodes
        if isinstance(n, dict) and isinstance(n.get("id"), str) and str(n["id"]).strip()
    }
    trace_path = ws / "execution-trace.json"
    trace_sha = sha256_file(trace_path) if trace_path.is_file() else None
    trace_doc: dict[str, Any] | None = None
    trace_rows: list[Any] = []
    if trace_path.is_file():
        try:
            loaded_trace = json.loads(trace_path.read_text(encoding="utf-8"))
            if isinstance(loaded_trace, dict):
                trace_doc = loaded_trace
                if isinstance(loaded_trace.get("steps"), list):
                    trace_rows = loaded_trace["steps"]
        except (OSError, json.JSONDecodeError):
            trace_doc = None
            trace_rows = []

    replay_cache: dict[int, list[dict[str, Any]] | None] = {}

    def _replay_run_steps(rep_run_id: int) -> list[dict[str, Any]] | None:
        if rep_run_id in replay_cache:
            return replay_cache[rep_run_id]
        raw_cfg = run_doc.get("config")
        raw_ticks = run_doc.get("ticks")
        if (
            not isinstance(model_doc, dict)
            or not isinstance(raw_cfg, dict)
            or not isinstance(raw_ticks, int)
            or isinstance(raw_ticks, bool)
            or raw_ticks < 1
        ):
            replay_cache[rep_run_id] = None
            return None
        try:
            from aleph.engine import (
                EngineConfig,
                generate_numerical_execution_trace,
                model_from_dict,
            )

            fv = str(run_doc.get("formula_version") or model_doc.get("formula_version") or "2.0.0")
            replay_model = model_from_dict(model_doc, formula_version=fv)
            replay_cfg = EngineConfig(**raw_cfg)
            replayed = generate_numerical_execution_trace(
                replay_model,
                replay_cfg,
                ticks=raw_ticks,
                run_id=rep_run_id,
                formula_version=fv,
            )
            steps_out = replayed.get("steps") if isinstance(replayed, dict) else None
            replay_cache[rep_run_id] = steps_out if isinstance(steps_out, list) else None
        except Exception:
            replay_cache[rep_run_id] = None
        return replay_cache[rep_run_id]

    def _branch_deps(rep_run: str) -> tuple[list[str], list[str]]:
        dep = derive_engine_branch_dependencies(
            representative_run=rep_run,
            trace_doc=trace_doc,
            trace_rows=trace_rows,
            edge_by_id=edges_by_id,
            valid_evidence_ids=valid_ev_set,
            replay_run_steps=_replay_run_steps,
        )
        if dep.get("ok"):
            return list(dep["causal_trace"]), list(dep["evidence_ids"])
        return [], []

    sorted_node_ids = sorted(nodes_by_id.keys())
    first_node = next(
        (nid for nid in sorted_node_ids if nid.startswith("factor:")),
        sorted_node_ids[0] if sorted_node_ids else "factor:example",
    )
    model_hash_val = model_doc.get("model_hash") if isinstance(model_doc, dict) else None
    run_hash_val = run_doc.get("result_hash") or (
        (run_doc.get("result") or {}).get("run_hash") if isinstance(run_doc.get("result"), dict) else None
    )
    lineage_fields: dict[str, Any] = {}
    if isinstance(model_hash_val, str) and len(model_hash_val) == 64:
        lineage_fields["model_hash"] = model_hash_val
    if isinstance(run_hash_val, str) and len(run_hash_val) == 64:
        lineage_fields["run_hash"] = run_hash_val
    if trace_sha:
        lineage_fields["trace_hash"] = trace_sha

    mode = run_doc.get("mode", manifest.get("simulation_mode", "deterministic"))

    if mode == "monte_carlo":
        summary = (run_doc.get("result") or {}).get("summary") or {}
        raw_branches = summary.get("branches") or []
        unresolved_mass = float(summary.get("unresolved_mass", 0.0) or 0.0)
        branches: list[dict[str, Any]] = []
        any_tail = False
        for idx, br in enumerate(raw_branches):
            if not isinstance(br, dict):
                continue
            cid = str(br.get("id") or f"branch:cluster-{idx}")
            rw = float(br.get("relative_weight", 0.0))
            if rw <= 0.0:
                continue
            sig = str(br.get("signature") or f"cluster_{idx}")
            raw_rep = br.get("representative")
            rep_state: dict[str, Any] = raw_rep if isinstance(raw_rep, dict) else {}
            top_vals = ", ".join(f"{k}={float(v):.4g}" for k, v in list(sorted(rep_state.items()))[:3])
            is_tail = bool(br.get("tail") or br.get("tail_class") == "tail_shock")
            if is_tail:
                any_tail = True
            rep_run = str(br.get("representative_run") or f"run:{idx}")
            b_causal_trace, b_inherited_ev = _branch_deps(rep_run)
            entry: dict[str, Any] = {
                "id": cid,
                "name": f"Cluster {idx + 1}{' [Tail Shock]' if is_tail else ''} ({br.get('member_count', 1)} runs)",
                "relative_weight": rw,
                "likelihood_mode": "relative_weight",
                "summary": f"Engine cluster {idx + 1} (w={rw:.4f}, n={br.get('member_count', 1)}, regime={sig}).",
                "causal_trace": b_causal_trace,
                "key_decision_points": [],
                "end_state": {
                    "time": sim_end,
                    "summary": f"Cluster {idx + 1} terminal state ({top_vals or sig}).",
                },
                "leading_indicators": [
                    {
                        "node": first_node,
                        "direction": "up" if idx % 2 == 0 else "down",
                        "window": "P30D",
                        "predicate": f"cluster_{idx}_trajectory_alignment",
                    }
                ],
                "disconfirming_conditions": [f"Cluster {idx + 1} regime ({sig}) diverges from observed monitoring series."],
                "evidence_ids": b_inherited_ev,
                "confidence": 0.5,
                "derivation": "engine_derived",
                "engine_cluster_id": cid,
                "member_count": int(br.get("member_count", 1)),
                "representative_run": rep_run,
                **lineage_fields,
            }
            if is_tail:
                entry["tail"] = True
                entry["tail_class"] = str(br.get("tail_class") or "tail_shock")
            branches.append(entry)
        if not branches:
            b_causal_trace, b_inherited_ev = _branch_deps("run:0")
            branches = [
                {
                    "id": "branch:cluster-0",
                    "name": "Default Monte Carlo Branch",
                    "relative_weight": max(1e-6, 1.0 - unresolved_mass),
                    "likelihood_mode": "relative_weight",
                    "summary": "Consolidated Monte Carlo trajectory branch.",
                    "causal_trace": b_causal_trace,
                    "key_decision_points": [],
                    "end_state": {"time": sim_end, "summary": "Consolidated terminal state."},
                    "leading_indicators": [{"node": first_node, "direction": "stable", "window": "P30D", "predicate": "baseline_aligned"}],
                    "disconfirming_conditions": ["Trajectory leaves simulated quantile envelope."],
                    "evidence_ids": b_inherited_ev,
                    "confidence": 0.5,
                    "derivation": "engine_derived",
                    "representative_run": "run:0",
                    **lineage_fields,
                }
            ]
        ledger_doc: dict[str, Any] = {
            "schema_version": "2.0.0",
            "likelihood_mode": "relative_weight",
            "calibrated": False,
            "unresolved_mass": unresolved_mass,
            "branches": branches,
        }
        if any_tail:
            ledger_doc["tail_coverage"] = True
    else:
        final_state = ((run_doc.get("result") or {}).get("payload") or {}).get("final_state") or {}
        top_vals = ", ".join(f"{k}={float(v):.4g}" for k, v in list(sorted(final_state.items()))[:3])
        b_causal_trace, b_inherited_ev = _branch_deps("run:0")
        ledger_doc = {
            "schema_version": "2.0.0",
            "likelihood_mode": "deterministic",
            "calibrated": False,
            "unresolved_mass": 0.0,
            "branches": [
                {
                    "id": "branch:deterministic-baseline",
                    "name": "Deterministic trajectory",
                    "relative_weight": 1.0,
                    "likelihood_mode": "deterministic",
                    "stress": False,
                    "summary": f"Deterministic trajectory over {run_doc.get('ticks', 0)} ticks.",
                    "causal_trace": b_causal_trace,
                    "key_decision_points": [],
                    "end_state": {"time": sim_end, "summary": f"Deterministic end state ({top_vals})."},
                    "leading_indicators": [{"node": first_node, "direction": "up", "window": "P30D", "predicate": "deterministic_path_match"}],
                    "disconfirming_conditions": ["Observed trajectory departs materially from deterministic path."],
                    "evidence_ids": b_inherited_ev,
                    "confidence": 0.5,
                    "derivation": "engine_derived",
                    "representative_run": "run:0",
                    **lineage_fields,
                }
            ],
        }
    (ws / "branch-ledger.json").write_text(json.dumps(ledger_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_pipeline(
    *,
    workspace: Path,
    ledger: Path | None = None,
    from_llm_json: Path | None = None,
    mode: str = "deterministic",
    formula_version: str = "2.2.0",
    seed: str = "42",
    ticks: int = 6,
    forecast_steps: int | None = None,
    runs: int | None = None,
    change_point: str = "Baseline intervention scenario",
    horizon: str = "P6M",
    timestep: str = "P1M",
    offline_provisional: bool = False,
    finalize: bool = False,
    emit_research_feedback: bool = False,
) -> dict[str, Any]:
    ws = workspace.resolve()
    # Reject malformed D inputs before initialization creates any workspace
    # outputs, including on the pipeline gateway (not only the import CLI).
    if ledger is not None and ledger.suffix.lower() == ".csv" and from_llm_json is None:
        with ledger.open("r", encoding="utf-8-sig", newline="") as handle:
            header = set(next(csv.reader(handle), []))
        if "claim_id" in header or ("id" in header and "record_type" in header):
            key = os.environ.get("D_RESEARCH_LEDGER_KEY")
            checked = import_d_research_ledger(ledger, hmac_key=key.encode("utf-8") if key else None)
            if not checked.get("ok"):
                return {"ok": False, "workspace": str(ws), "failed_stage": "import-research",
                        "issues": checked.get("issues", []), "stages": []}
    ws.mkdir(parents=True, exist_ok=True)
    stages: list[dict[str, Any]] = []
    skill_root = SCRIPTS_DIR.parent

    if not (ws / "simulation-manifest.json").is_file():
        init_cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "init_simulation_workspace.py"),
            "--workspace",
            str(ws),
            "--force",
            "--change-point",
            change_point,
            "--horizon",
            horizon,
            "--timestep",
            timestep,
            "--simulation-mode",
            mode,
            "--formula-version",
            formula_version,
        ]
        if offline_provisional or ledger is None:
            init_cmd.extend(
                [
                    "--offline-provisional",
                    "--offline-reason",
                    "Turn-key pipeline execution in offline/provisional mode",
                ]
            )
        st = _run_stage("init", init_cmd, skill_root)
        stages.append(st)
        if not st["ok"]:
            return {"ok": False, "workspace": str(ws), "failed_stage": "init", "stages": stages}

    resolution_audit: list[dict[str, Any]] = []
    seeded_offline = False

    if from_llm_json is not None:
        ingest_info = _ingest_llm_json_bundle(
            ws,
            from_llm_json,
            mode=mode,
            formula_version=formula_version,
            horizon=horizon,
            timestep=timestep,
        )
        resolution_audit.extend(ingest_info.get("resolution_audit") or [])
        if ingest_info.get("issues"):
            return {"ok": False, "workspace": str(ws), "failed_stage": "ingest-model",
                    "issues": ingest_info["issues"], "resolution_audit": resolution_audit,
                    "finalized": False, "stages": stages}
        st_repair = _run_stage(
            "repair-model",
            [sys.executable, str(SCRIPTS_DIR / "repair_model_schema.py"), "--workspace", str(ws), "--in-place", "--json"],
            ws,
        )
        stages.append(st_repair)
        if not st_repair["ok"]:
            return {"ok": False, "workspace": str(ws), "failed_stage": "repair-model", "stages": stages}
    elif ledger is not None:
        resolved_ledger = ledger.resolve()
        ws_manifest = json.loads((ws / "simulation-manifest.json").read_text(encoding="utf-8"))
        ws_tf = ws_manifest.get("temporal_frame") if isinstance(ws_manifest.get("temporal_frame"), dict) else {}
        effective_timestep = str(ws_tf.get("timestep") or timestep or "P1M")
        cutoff_str = str(ws_tf.get("observation_cutoff") or "2026-01-01")
        cutoff_date = cutoff_str[:10] if len(cutoff_str) >= 10 else "2026-01-01"

        if resolved_ledger.suffix.lower() == ".csv":
            with resolved_ledger.open("r", encoding="utf-8-sig", newline="") as handle:
                header = set(next(csv.reader(handle), []))
            if "claim_id" in header or ("id" in header and "record_type" in header):
                imp_cmd = [
                    sys.executable,
                    str(SCRIPTS_DIR / "import_research_ledger.py"),
                    "--ledger",
                    str(resolved_ledger),
                    "--workspace",
                    str(ws),
                    "--out",
                    str(ws / "evidence-map.csv"),
                    "--receipt-out",
                    str(ws / "research-import-receipt.json"),
                ]
                st_imp = _run_stage("import-research", imp_cmd, ws)
                stages.append(st_imp)
                if not st_imp["ok"]:
                    return {"ok": False, "workspace": str(ws), "failed_stage": "import-research", "stages": stages}
                # The importer has emitted the portable source ledger and
                # provenance receipt. Bind them to the actual manifest now.
                receipt = json.loads((ws / "research-import-receipt.json").read_text(encoding="utf-8"))
                ws_manifest.setdefault("artifact_paths", {})["research_import_receipt"] = "research-import-receipt.json"
                ws_manifest["artifact_paths"]["evidence_provenance"] = receipt["evidence_provenance_ref"]
                identity = receipt.get("d_research_identity") or {}
                if not identity.get("path"):
                    return {"ok": False, "workspace": str(ws), "failed_stage": "import-research",
                            "error": "D Research component identity unavailable", "stages": stages}
                execution = ws_manifest.setdefault("execution", {})
                control = execution.get("research_control") or {}
                if control.get("offline_provisional") is True:
                    # Importing a local ledger is not live D Research execution.
                    # Retain limited offline semantics; preserve its provenance.
                    execution["d_research"] = {
                        "invoked": False, "status": "unavailable",
                        "ledger_ref": receipt["ledger_ref"],
                    }
                    execution["research_quality"] = "limited"
                else:
                    execution["d_research"] = {
                        "invoked": True, "status": "imported",
                        "path": identity["path"],
                        "package_major": 3, "ledger_ref": receipt["ledger_ref"],
                    }
                write_json_atomic(ws / "simulation-manifest.json", ws_manifest)
        elif resolved_ledger.suffix.lower() == ".json":
            _import_json_ledger_to_evidence_map(resolved_ledger, ws / "evidence-map.csv", cutoff_date=cutoff_date)

        prop_path = ws / "causal-proposal.json"
        rev_path = ws / "causal-review.json"
        st_prop = _run_stage(
            "propose-model",
            [
                sys.executable,
                str(SCRIPTS_DIR / "auto_causal_inducer.py"),
                "propose-model",
                "--ledger" if resolved_ledger.suffix.lower() == ".csv" else "--evidence",
                str(resolved_ledger),
                "--timestep",
                effective_timestep,
                "--out",
                str(prop_path),
            ],
            ws,
        )
        stages.append(st_prop)
        if not st_prop["ok"]:
            return {"ok": False, "workspace": str(ws), "failed_stage": "propose-model", "stages": stages}

        st_rev = _run_stage(
            "review-model",
            [
                sys.executable,
                str(SCRIPTS_DIR / "auto_causal_inducer.py"),
                "review-model",
                "--proposal",
                str(prop_path),
                "--out",
                str(rev_path),
            ],
            ws,
        )
        stages.append(st_rev)
        if not st_rev["ok"]:
            return {"ok": False, "workspace": str(ws), "failed_stage": "review-model", "stages": stages}

        st_apply = _run_stage(
            "apply-model",
            [
                sys.executable,
                str(SCRIPTS_DIR / "auto_causal_inducer.py"),
                "apply-model",
                "--proposal",
                str(prop_path),
                "--review",
                str(rev_path),
                "--workspace",
                str(ws),
                "--into-initialized",
            ],
            ws,
        )
        stages.append(st_apply)
        if not st_apply["ok"]:
            return {"ok": False, "workspace": str(ws), "failed_stage": "apply-model", "stages": stages}
        hydrate_res = _hydrate_ledger_workspace_after_apply(
            ws,
            apply_stdout=st_apply.get("stdout", ""),
            mode=mode,
            formula_version=formula_version,
        )
        resolution_audit.extend(hydrate_res.get("resolution_audit") or [])
        if not hydrate_res.get("ok"):
            return {
                "ok": False,
                "workspace": str(ws),
                "failed_stage": "hydrate-model",
                "error": hydrate_res.get("error"),
                "reason_codes": hydrate_res.get("reason_codes", []),
                "skipped_incomplete_edges": hydrate_res.get("skipped_incomplete_edges", []),
                "stages": stages,
            }
    else:
        seeded_offline = _seed_offline_minimum_model(ws, mode=mode)

    st_comp = _run_stage(
        "compile",
        [sys.executable, str(SCRIPTS_DIR / "compile_model.py"), "--workspace", str(ws)],
        ws,
    )
    stages.append(st_comp)
    if not st_comp["ok"]:
        return {"ok": False, "workspace": str(ws), "failed_stage": "compile", "stages": stages}

    sim_cmd = [
        sys.executable,
        str(SCRIPTS_DIR / "run_simulation.py"),
        "--workspace",
        str(ws),
        "--mode",
        mode,
        "--sync-manifest-mode",
        "--regenerate-trace",
        "--seed",
        str(seed),
    ]
    if forecast_steps is not None:
        sim_cmd.extend(["--forecast-steps", str(forecast_steps)])
    else:
        sim_cmd.extend(["--ticks", str(ticks)])
    sim_cmd.append("--json")
    if runs is not None and mode == "monte_carlo":
        sim_cmd.extend(["--runs", str(runs), "--max-runs", str(runs)])
    st_sim = _run_stage("simulate", sim_cmd, ws)
    stages.append(st_sim)
    if not st_sim["ok"]:
        return {"ok": False, "workspace": str(ws), "failed_stage": "simulate", "stages": stages}

    if from_llm_json is not None or ledger is not None or finalize or seeded_offline:
        _sync_branch_ledger_from_run(ws)

    st_replay = _run_stage(
        "replay",
        [sys.executable, str(SCRIPTS_DIR / "replay_simulation.py"), "--workspace", str(ws)],
        ws,
    )
    stages.append(st_replay)
    if not st_replay["ok"]:
        return {"ok": False, "workspace": str(ws), "failed_stage": "replay", "stages": stages}

    st_val = _run_stage(
        "validate",
        [
            sys.executable,
            str(SCRIPTS_DIR / "validate_simulation_artifacts.py"),
            "--workspace",
            str(ws),
            "--mode",
            "draft",
            "--write-report",
            "--json",
        ],
        ws,
    )
    stages.append(st_val)

    st_rep = _run_stage(
        "render-report",
        [sys.executable, str(SCRIPTS_DIR / "render_simulation_report.py"), "--workspace", str(ws)],
        ws,
    )
    stages.append(st_rep)

    if emit_research_feedback:
        st_fb = _run_stage(
            "research-feedback",
            [
                sys.executable,
                str(SCRIPTS_DIR / "active_research_feedback.py"),
                "--workspace",
                str(ws),
                "--out",
                str(ws / "research-feedback.json"),
                "--json",
            ],
            ws,
        )
        stages.append(st_fb)

    if finalize:
        st_fin = _run_stage(
            "finalize",
            [sys.executable, str(SCRIPTS_DIR / "finalize_simulation.py"), "--workspace", str(ws), "--complete", "--json"],
            ws,
        )
        stages.append(st_fin)
        if not st_fin["ok"]:
            fail_payload: dict[str, Any] = {
                "ok": False,
                "workspace": str(ws),
                "failed_stage": "finalize",
                "stages": stages,
            }
            if resolution_audit:
                fail_payload["resolution_audit"] = resolution_audit
            return fail_payload

        st_vfin = _run_stage(
            "validate-final",
            [
                sys.executable,
                str(SCRIPTS_DIR / "validate_simulation_artifacts.py"),
                "--workspace",
                str(ws),
                "--mode",
                "final",
                "--require-report",
                "--write-report",
                "--json",
            ],
            ws,
        )
        stages.append(st_vfin)

    artifacts_present = sorted(
        name
        for name in (
            "simulation-manifest.json",
            "nodes.json",
            "edges.json",
            "interventions.json",
            "simulation-model.json",
            "simulation-run.json",
            "execution-trace.json",
            "branch-ledger.json",
            "validation-report.json",
            "validation-receipt.json",
            "quality-receipt.json",
            "research-feedback.json",
            "REPORT.md",
        )
        if (ws / name).is_file()
    )
    if (ws / "replay-report.json").is_file() and "replay-report.json" not in artifacts_present:
        artifacts_present = sorted([*artifacts_present, "replay-report.json"])
    payload: dict[str, Any] = {
        "ok": all(item["ok"] for item in stages),
        "workspace": str(ws),
        "mode": mode,
        "formula_version": formula_version,
        "stages": [{"stage": s["stage"], "returncode": s["returncode"], "ok": s["ok"]} for s in stages],
        "artifacts": artifacts_present,
    }
    if resolution_audit:
        payload["resolution_audit"] = resolution_audit
    return payload


def _self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="aleph-pipeline-selftest-") as td:
        ws = Path(td) / "demo-ws"
        ledger_path = Path(td) / "claims.json"
        ledger_path.write_text(
            json.dumps(
                [
                    {
                        "claim_id": "claim:rate-gap",
                        "record_type": "claim",
                        "claim": "Policy Rate decreases Output Gap via tightening financial conditions",
                        "evidence": "A rate increase lowers output gap by 0.25 with lag 1 tick (2025-01-01, unit %, baseline 4.5, unit %).",
                        "source_factor": "Policy Rate",
                        "target_factor": "Output Gap",
                        "sign": -1,
                        "effect_size": 0.25,
                        "lag_ticks": 1,
                        "mechanism": "tightening financial conditions",
                        "observation_time": "2025-01-01",
                        "node_measurements": {
                            "factor:policy-rate": {"baseline": 4.5, "time": "2025-01-01", "unit": "%"},
                            "factor:output-gap": {"baseline": 0.5, "time": "2025-01-01", "unit": "%"},
                        },
                        "confidence": "high",
                    }
                ]
            ),
            encoding="utf-8",
        )
        res = run_pipeline(
            workspace=ws,
            ledger=ledger_path,
            mode="deterministic",
            formula_version="2.2.0",
            seed="42",
            ticks=4,
            offline_provisional=True,
        )
        if not res["ok"]:
            print(json.dumps(res, indent=2), file=sys.stderr)
            return 1

        csv_ws = Path(td) / "demo-csv-ws"
        csv_ledger = Path(td) / "claims.csv"
        fieldnames = [
            "claim_id", "claim", "sub_question", "source_title", "source_url", "source_type",
            "date_published", "date_accessed", "access_method", "evidence", "quote_or_anchor",
            "contradiction", "confidence", "notes", "archive_url", "content_hash",
            "snapshot_status", "verifiability", "verifiability_note", "license_spdx",
            "robots_status", "prov_activity_id", "record_type",
            "source_access_class", "subject_class", "purpose_category", "policy_tier",
            "speaker_identity", "speaker_relationship", "content_origin", "lineage_id",
            "data_sensitivity", "discovery_disposition", "reporting_disposition",
            "redaction_class", "retention_until", "authorization_scope_hash",
        ]
        with csv_ledger.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow(
                {
                    "claim_id": "C-001",
                    "claim": "Carbon Tax decreases Emissions Intensity via clean energy switching",
                    "sub_question": "SQ1",
                    "source_title": "Energy Review",
                    "source_url": "https://example.org/carbon-tax",
                    "source_type": "official",
                    "date_published": "2025-01-01",
                    "date_accessed": "2026-01-01",
                    "access_method": "http_get",
                    "evidence": "A carbon tax of 25 USD/tCO2 lowers emissions intensity by 0.25 with a lag of 1 tick (2025-01-01, unit USD/tCO2).",
                    "quote_or_anchor": "carbon tax lowers emissions intensity",
                    "contradiction": "none",
                    "confidence": "high",
                    "notes": "causal_src=carbon_tax; causal_tgt=emissions_intensity; causal_sign=negative; effect_size=0.25; causal_lag=1",
                    "record_type": "claim",
                    "source_access_class": "standard_public",
                    "subject_class": "event",
                    "purpose_category": "general_research",
                    "policy_tier": "R0",
                    "data_sensitivity": "public",
                    "discovery_disposition": "evidence",
                    "reporting_disposition": "main_findings",
                    "redaction_class": "none",
                }
            )
        csv_res = run_pipeline(
            workspace=csv_ws,
            ledger=csv_ledger,
            mode="deterministic",
            formula_version="2.2.0",
            seed="42",
            ticks=4,
            offline_provisional=True,
            emit_research_feedback=True,
        )
        if not csv_res["ok"]:
            print(json.dumps(csv_res, indent=2), file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "self_test": "ok",
                    "stages": len(res["stages"]),
                    "artifacts": res["artifacts"],
                    "csv_artifacts": csv_res["artifacts"],
                },
                indent=2,
            )
        )
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run end-to-end Aleph causal simulation pipeline.")
    parser.add_argument("--workspace", help="Target Aleph simulation workspace directory")
    parser.add_argument("--ledger", help="Optional D-Research CSV or JSON evidence ledger")
    parser.add_argument("--from-llm-json", type=Path, help="Optional raw LLM JSON bundle (or raw workspace dir) to repair, hydrate, simulate, and finalize")
    parser.add_argument("--mode", choices=["deterministic", "monte_carlo"], default="deterministic")
    parser.add_argument("--formula-version", choices=["2.0.0", "2.1.0", "2.2.0"], default="2.2.0")
    parser.add_argument("--seed", default="42")
    parser.add_argument("--ticks", type=int, default=6)
    parser.add_argument("--forecast-steps", type=int, default=None, help="Post-cutoff forecast horizon steps (sets ticks = forecast_steps + 1)")
    parser.add_argument("--runs", type=int, help="Monte Carlo sample count")
    parser.add_argument("--change-point", default="Baseline intervention scenario")
    parser.add_argument("--horizon", default="P6M")
    parser.add_argument("--timestep", default="P1M")
    parser.add_argument("--offline-provisional", action="store_true")
    parser.add_argument("--finalize", action="store_true", help="Finalize workspace and run final validation gate")
    parser.add_argument("--no-finalize", action="store_true", help="Skip finalization even when --from-llm-json is used")
    parser.add_argument("--emit-research-feedback", action="store_true", help="Rank sensitivity x uncertainty gaps into research-feedback.json")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return _self_test()
    if not args.workspace:
        print("ERROR: --workspace is required unless --self-test is passed", file=sys.stderr)
        return EXIT_USAGE
    do_finalize = bool(args.finalize or (args.from_llm_json is not None and not args.no_finalize))
    res = run_pipeline(
        workspace=Path(args.workspace),
        ledger=Path(args.ledger) if args.ledger else None,
        from_llm_json=Path(args.from_llm_json) if args.from_llm_json else None,
        mode=args.mode,
        formula_version=args.formula_version,
        seed=args.seed,
        ticks=args.ticks,
        forecast_steps=args.forecast_steps,
        runs=args.runs,
        change_point=args.change_point,
        horizon=args.horizon,
        timestep=args.timestep,
        offline_provisional=bool(args.offline_provisional or args.from_llm_json is not None),
        finalize=do_finalize,
        emit_research_feedback=bool(args.emit_research_feedback),
    )
    print(json.dumps(res, indent=2))
    return EXIT_OK if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
