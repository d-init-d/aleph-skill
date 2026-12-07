"""Uncertainty-weighted sensitivity feedback loop for targeted follow-up research."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .engine import EngineConfig, compile_model, run_deterministic
from .io import canonical_hash, load_json_secure, write_json_atomic

FEEDBACK_SCHEMA_VERSION = "aleph.research-feedback/v1"


def _load_list_artifact(workspace: Path, filenames: tuple[str, ...]) -> list[dict[str, Any]]:
    for name in filenames:
        candidate = workspace / name
        if not candidate.is_file():
            continue
        data, issues = load_json_secure(candidate)
        if not issues and isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    return []


def _extract_sensitivity_swings(
    report: dict[str, Any] | None,
) -> dict[str, float]:
    """Normalize parameter/edge swing magnitudes from OAT, Morris, or Sobol reports."""
    swings: dict[str, float] = {}
    if not isinstance(report, dict):
        return swings
    analysis = report.get("analysis")
    source_dict = analysis if isinstance(analysis, dict) else report

    # OAT: {"effects": {param: {"abs_max": float, ...}}}
    effects = source_dict.get("effects")
    if isinstance(effects, dict):
        for key, item in effects.items():
            if isinstance(item, dict):
                raw = item.get("abs_max", item.get("swing"))
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                    swings[str(key)] = max(swings.get(str(key), 0.0), abs(float(raw)))

    # Morris: {"summary": {param: {"mu_star": float, ...}}}
    summary = source_dict.get("summary")
    if isinstance(summary, dict):
        for key, item in summary.items():
            if isinstance(item, dict):
                raw = item.get("mu_star", item.get("sigma"))
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                    swings[str(key)] = max(swings.get(str(key), 0.0), abs(float(raw)))

    # Generic list: [{"edge_id"/"parameter_id"/"id": ..., "swing": ...}]
    ranked = report.get("rankings") or source_dict.get("rankings")
    if isinstance(ranked, list):
        for item in ranked:
            if not isinstance(item, dict):
                continue
            target_id = str(item.get("edge_id") or item.get("parameter_id") or item.get("id") or "").strip()
            raw = item.get("swing", item.get("sensitivity_swing", item.get("abs_max")))
            if target_id and isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
                swings[target_id] = max(swings.get(target_id, 0.0), abs(float(raw)))
    return swings


def _compute_workspace_oat_swings(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    interventions: list[dict[str, Any]],
) -> dict[str, float]:
    """Run lightweight OAT perturbations on edge base_strength across workspace edges."""
    swings: dict[str, float] = {}
    if not nodes or not edges:
        return swings
    try:
        base_model = compile_model(nodes, edges, interventions=interventions, formula_version="2.2.0")
        cfg = EngineConfig(mode="deterministic", seed="research-feedback")
        base_run = run_deterministic(base_model, cfg, ticks=4)
    except Exception:
        return swings
    if not base_run.get("ok"):
        return swings
    base_state = (base_run.get("payload") or {}).get("final_state") or {}
    endog_ids = [
        str(n["id"])
        for n in nodes
        if isinstance(n.get("id"), str) and str(n.get("role", "endogenous")) == "endogenous"
    ]
    eval_ids = endog_ids or [str(k) for k in base_state]

    for edge in base_model.edges:
        orig_strength = float(edge.strength)
        step = max(0.05, abs(orig_strength) * 0.25)
        max_dev = 0.0
        for candidate_val in (orig_strength + step, max(0.0, orig_strength - step)):
            cand_edges: list[dict[str, Any]] = []
            for raw in edges:
                cloned = dict(raw)
                if str(raw.get("id")) == edge.id:
                    cloned["base_strength"] = candidate_val
                cand_edges.append(cloned)
            try:
                cand_model = compile_model(
                    nodes, cand_edges, interventions=interventions, formula_version="2.2.0"
                )
                cand_run = run_deterministic(cand_model, cfg, ticks=4)
            except Exception:
                continue
            if not cand_run.get("ok"):
                continue
            cand_state = (cand_run.get("payload") or {}).get("final_state") or {}
            dev = sum(
                abs(float(cand_state.get(nid, 0.0)) - float(base_state.get(nid, 0.0)))
                for nid in eval_ids
                if isinstance(cand_state.get(nid), (int, float))
                and isinstance(base_state.get(nid), (int, float))
            )
            max_dev = max(max_dev, dev)
        swings[edge.id] = round(max_dev, 6)
    return swings


def generate_research_feedback(
    workspace: Path,
    *,
    sensitivity_report: dict[str, Any] | None = None,
    top_k: int = 5,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Rank uncertain causal edges and assumptions by sensitivity x uncertainty x grounding gap."""
    ws = workspace.resolve()
    nodes = _load_list_artifact(ws, ("nodes.json", "candidate-nodes.json"))
    edges = _load_list_artifact(ws, ("edges.json", "candidate-edges.json"))
    interventions = _load_list_artifact(ws, ("interventions.json",))

    assumptions_path = ws / "assumptions.json"
    gap_targets: dict[str, list[str]] = {}
    if assumptions_path.is_file():
        assump_doc, issues = load_json_secure(assumptions_path)
        if not issues and isinstance(assump_doc, dict):
            for gap in assump_doc.get("gaps") or []:
                if isinstance(gap, dict) and isinstance(gap.get("target_id"), str):
                    tid = str(gap["target_id"])
                    gap_targets.setdefault(tid, []).append(str(gap.get("gap_type") or "gap"))

    swings = _extract_sensitivity_swings(sensitivity_report)
    if not swings:
        swings = _compute_workspace_oat_swings(nodes, edges, interventions)

    nodes_by_id = {str(n.get("id")): n for n in nodes if isinstance(n.get("id"), str)}
    items: list[dict[str, Any]] = []

    for edge in edges:
        edge_id = str(edge.get("id") or "")
        src_id = str(edge.get("from") or "")
        tgt_id = str(edge.get("to") or "")
        src_label = str((nodes_by_id.get(src_id) or {}).get("name") or src_id)
        tgt_label = str((nodes_by_id.get(tgt_id) or {}).get("name") or tgt_id)
        conf_raw = edge.get("evidence_confidence", edge.get("confidence", 0.5))
        conf = float(conf_raw) if isinstance(conf_raw, (int, float)) and not isinstance(conf_raw, bool) else 0.5
        conf = max(0.0, min(1.0, conf))

        swing = swings.get(edge_id, 0.0)
        if swing == 0.0:
            # Match sensitivity report keyed by parameter name referencing edge_id prefix
            for key, val in swings.items():
                if edge_id in key or key in edge_id:
                    swing = max(swing, val)
        edge_gaps = sorted(set(gap_targets.get(edge_id, [])))
        if edge.get("status") in {"incomplete", "assumption", "hypothesis"} and "status_unverified" not in edge_gaps:
            edge_gaps.append("status_unverified")
        gap_mult = 1.5 if edge_gaps else 1.0
        base_strength = edge.get("base_strength", edge.get("strength", 0.5))
        eff_swing = swing if swing > 0.0 else (
            abs(float(base_strength)) * 0.25 if isinstance(base_strength, (int, float)) else 0.1
        )
        info_val = round(eff_swing * (1.0 - conf) * gap_mult + (0.01 if edge_gaps else 0.0), 6)

        items.append(
            {
                "target_id": edge_id,
                "kind": "edge",
                "from": src_id,
                "to": tgt_id,
                "label": f"{src_label} -> {tgt_label}",
                "sensitivity_swing": round(eff_swing, 6),
                "confidence": round(conf, 4),
                "grounding_gap_multiplier": gap_mult,
                "open_gaps": edge_gaps,
                "information_value": info_val,
                "suggested_queries": {
                    "en": f'"{src_label}" "{tgt_label}" empirical elasticity OR lag mechanism',
                    "vi": f'"{src_label}" "{tgt_label}" cơ chế tác động độ trễ thực nghiệm',
                },
                "recommended_d_research_command": (
                    f'node scripts/run_python.mjs scripts/evidence_ledger.py append '
                    f'--file research-output/shards/feedback-{edge_id.replace(":", "-")}.ledger.csv '
                    f'--claim "{src_label} -> {tgt_label}" --sub-question "SQ-feedback" --fill-defaults'
                ),
                "target_ledger_shard": f'research-output/shards/feedback-{edge_id.replace(":", "-")}.ledger.csv',
            }
        )

    for node in nodes:
        nid = str(node.get("id") or "")
        n_gaps = sorted(set(gap_targets.get(nid, [])))
        if not n_gaps and node.get("status") != "assumption":
            continue
        label = str(node.get("name") or nid)
        conf_raw = node.get("confidence", 0.4)
        conf = float(conf_raw) if isinstance(conf_raw, (int, float)) and not isinstance(conf_raw, bool) else 0.4
        conf = max(0.0, min(1.0, conf))
        incident_swing = max(
            (item["sensitivity_swing"] for item in items if nid in (item.get("from"), item.get("to"))),
            default=0.2,
        )
        gap_mult = 1.5
        info_val = round(incident_swing * (1.0 - conf) * gap_mult, 6)
        items.append(
            {
                "target_id": nid,
                "kind": "node",
                "label": label,
                "sensitivity_swing": round(incident_swing, 6),
                "confidence": round(conf, 4),
                "grounding_gap_multiplier": gap_mult,
                "open_gaps": n_gaps or ["assumption_baseline"],
                "information_value": info_val,
                "suggested_queries": {
                    "en": f'"{label}" baseline historical observation series official dataset',
                    "vi": f'"{label}" số liệu nền chuỗi thời gian chính thức',
                },
                "recommended_d_research_command": (
                    f'node scripts/run_python.mjs scripts/evidence_ledger.py append '
                    f'--file research-output/shards/feedback-{nid.replace(":", "-")}.ledger.csv '
                    f'--claim "{label} baseline verification" --sub-question "SQ-baseline" --fill-defaults'
                ),
                "target_ledger_shard": f'research-output/shards/feedback-{nid.replace(":", "-")}.ledger.csv',
            }
        )

    items.sort(key=lambda x: (-float(x["information_value"]), str(x["target_id"])))
    top_items = items[: max(1, int(top_k))]

    payload: dict[str, Any] = {
        "schema_version": FEEDBACK_SCHEMA_VERSION,
        "workspace": str(ws),
        "total_candidates": len(items),
        "top_k": len(top_items),
        "top_uncertainties": top_items,
        "suggested_queries": [item["suggested_queries"] for item in top_items],
        "recommended_d_research_commands": [item["recommended_d_research_command"] for item in top_items],
        "target_ledger_shards": [item["target_ledger_shard"] for item in top_items],
    }
    payload["feedback_hash"] = canonical_hash(payload)

    target_out = out_path if out_path is not None else (ws / "research-feedback.json")
    write_json_atomic(target_out, payload)
    return payload
