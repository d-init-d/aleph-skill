"""Strict semantic validation for Aleph workspaces (1.2 dual-read + 2.0/2.1 write path)."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from . import (
    FORMULA_VERSION,
    FORMULA_VERSION_2_2,
    LEGACY_FORMULA_VERSION,
    SCHEMA_VERSION,
    SCHEMA_VERSION_2_1,
    SUPPORTED_FORMULA_VERSIONS,
    SUPPORTED_SCHEMA_VERSIONS,
    VALIDATOR_VERSION,
)
from .calibration_lineage import verify_lineage
from .engine import (
    ComputationalModel,
    EngineConfig,
    generate_numerical_execution_trace,
    inspect_execution_health,
    model_from_dict,
    run_deterministic,
    run_monte_carlo,
    semantic_result_payload,
)
from .execution_binding import BINDING_V1, BINDING_V2, BINDING_V3, build_trace_execution_binding
from .formula import replay_trace_row
from .io import (
    ResourceLimitError,
    canonical_hash,
    load_json_secure,
    load_jsonl_secure,
    load_workspace_artifact,
    sha256_file,
    validate_workspace_budget,
)
from .issues import CheckResult, Issue, issue
from .paths import resolve_in_workspace, validate_relative_artifact_path
from .privacy import privacy_intake
from .schema import (
    ACTOR_FIELDS,
    ADAPTIVE_SCOPE_FIELDS,
    ADJUDICATION_FIELDS,
    ADJUDICATION_RESULT_FIELDS,
    ARTIFACT_INDEX_FIELDS,
    ARTIFACT_PATH_FIELDS,
    ASSUMPTION_FIELDS,
    ASSURANCE_TIER,
    BRANCH_END_STATE_FIELDS,
    BRANCH_FIELDS,
    BRANCH_LEDGER_FIELDS,
    CALIBRATION_FIELDS,
    CHANGE_POINT_FIELDS,
    CHECKPOINT_AUDIT_ENTRY_FIELDS,
    CHECKPOINT_FIELDS,
    COMPLEXITY_DIMENSIONS,
    CONTEXT_MODIFIER_FIELDS,
    D_RESEARCH_FIELDS,
    DECOMPOSITION_FIELDS,
    EDGE_FIELDS,
    EDGE_STATUS,
    EFFECT_PARAMETER_FIELDS,
    ENGINE_CONFIG_FIELDS,
    EPISTEMIC_STATUS,
    EVIDENCE_COLUMNS,
    EXECUTION_FIELDS,
    EXTENSION_KEY_RE,
    FINALIZATION_FIELDS,
    GATE_COMPARE_OPS,
    GATE_CONDITION_FIELDS,
    GATE_FIELDS,
    GATE_OPS,
    HUMAN_TRACK_LEDGER_FIELDS,
    INPUT_MODES,
    INTERVENTION_FIELDS,
    INTERVENTION_OPS,
    INTERVENTION_RELEASE_POLICIES,
    KNOWN_MANIFEST_FIELDS,
    LAG_FIELDS,
    LAG_TYPES,
    LEADING_INDICATOR_FIELDS,
    LEGACY_STATUS,
    MATERIALITY,
    MIGRATION_FIELDS,
    NODE_DETAILS_FIELDS,
    NODE_FIELDS,
    NODE_SENSITIVITY_FIELDS,
    NODE_STATE_FIELDS,
    NODE_TRIGGER_FIELDS,
    NODE_TYPES,
    NODE_V2_1_EXTRA_FIELDS,
    PREDICTED_RESPONSE_FIELDS,
    RECEIPT_REFERENCE_FIELDS,
    RELATION_ALLOWED,
    REPORT_SECTIONS,
    RESEARCH_CLAIM_FIELDS,
    RESEARCH_CONTROL_FIELDS,
    RESEARCH_TRACK_FIELDS,
    RETENTION_MODES,
    RETENTION_UNITS,
    RETRIEVAL_STATUSES,
    ROLEPLAY_HYPOTHESIS_FIELDS,
    ROLEPLAY_TRACK_FIELDS,
    SCOPE_FIELDS,
    SOURCE_TIERS,
    SUBAGENTS_FIELDS,
    SUBJECT_CLASS,
    TAIL_CLASSES,
    TEMPORAL_FRAME_FIELDS,
    TIMELINE_LABELS,
    TIMELINE_MODES,
    TRACE_ROW_FIELDS,
    TRANSFORM_PARAMETER_FIELDS,
    TRANSFORMS,
    check_annotated_edge_lag_consistency,
    derive_engine_branch_dependencies,
    ensure_list,
    has_id_prefix,
    is_bool,
    is_int,
    is_number,
    nonempty_str,
    parse_duration_seconds,
    parse_time,
    parse_timestep_seconds,
    refuse_string_number,
    reject_unknown_fields,
    unit_interval,
)


def _check(cid: str, issues: list[Issue], metrics: dict[str, Any] | None = None) -> CheckResult:
    errors = [i for i in issues if i.severity == "error"]
    return CheckResult(id=cid, status="fail" if errors else "pass", metrics=metrics or {}, issues=list(issues))


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _validate_scalar_spec(
    value: Any,
    pointer: str,
    issues: list[Issue],
) -> tuple[float | None, tuple[float, float] | None]:
    """Validate a number/distribution and return representative plus support."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        parsed = refuse_string_number(value, pointer, issues)
        return parsed, (parsed, parsed) if parsed is not None else None
    if not isinstance(value, dict):
        issues.append(issue("TYPE", pointer=pointer, message="must be a number or scalar distribution"))
        return None, None
    distribution_name = value.get("distribution")
    type_name = value.get("type")
    if (
        distribution_name is not None
        and type_name is not None
        and distribution_name != type_name
    ):
        issues.append(
            issue(
                "SCHEMA",
                pointer=pointer,
                message="distribution and type aliases must agree",
                expected=distribution_name,
                actual=type_name,
            )
        )
        return None, None
    kind = distribution_name if distribution_name is not None else type_name
    if not isinstance(kind, str) or kind not in {"fixed", "uniform", "triangular", "normal"}:
        issues.append(issue("ENUM", pointer=f"{pointer}/distribution", actual=kind))
        return None, None
    required = {
        "fixed": {"value"},
        "uniform": {"min", "max"},
        "triangular": {"min", "mode", "max"},
        "normal": {"mean", "sd"},
    }[kind]
    allowed = required | {"distribution", "type"}
    reject_unknown_fields(value, frozenset(allowed), pointer, issues)
    numbers: dict[str, float] = {}
    for field in required:
        if field not in value:
            issues.append(issue("MISSING_FIELD", pointer=f"{pointer}/{field}", message="required"))
            continue
        parsed = refuse_string_number(value.get(field), f"{pointer}/{field}", issues)
        if parsed is not None:
            numbers[field] = parsed
    if len(numbers) != len(required):
        return None, None
    if kind == "fixed":
        return numbers["value"], (numbers["value"], numbers["value"])
    if kind == "uniform":
        if not numbers["min"] < numbers["max"]:
            issues.append(issue("RANGE", pointer=pointer, message="uniform requires min < max"))
        return (numbers["min"] + numbers["max"]) / 2.0, (numbers["min"], numbers["max"])
    if kind == "triangular":
        if not numbers["min"] <= numbers["mode"] <= numbers["max"] or numbers["min"] == numbers["max"]:
            issues.append(issue("RANGE", pointer=pointer, message="triangular requires min <= mode <= max and non-degenerate support"))
        return numbers["mode"], (numbers["min"], numbers["max"])
    if numbers["sd"] <= 0:
        issues.append(issue("RANGE", pointer=f"{pointer}/sd", message="must be positive"))
    return numbers["mean"], None


def validate_paths(manifest: dict[str, Any], workspace: Path) -> CheckResult:
    issues: list[Issue] = []
    artifact_paths = manifest.get("artifact_paths") or {}
    if not isinstance(artifact_paths, dict):
        issues.append(issue("TYPE", pointer="artifact_paths", message="must be object"))
        return _check("paths", issues)
    reject_unknown_fields(artifact_paths, ARTIFACT_PATH_FIELDS, "manifest.artifact_paths", issues)
    for required in (
        "nodes",
        "edges",
        "actors",
        "human_track_ledger",
        "evidence_map",
        "branch_ledger",
        "final_report",
    ):
        if required not in artifact_paths:
            issues.append(issue("MISSING_FIELD", pointer=f"artifact_paths.{required}", message="required core artifact path"))
    if "propagation_trace" not in artifact_paths and "execution_trace" not in artifact_paths:
        issues.append(
            issue(
                "MISSING_FIELD",
                pointer="artifact_paths.propagation_trace",
                message="required core artifact path (propagation_trace or execution_trace)",
            )
        )
    elif "propagation_trace" in artifact_paths and "execution_trace" in artifact_paths:
        exec_raw = artifact_paths.get("execution_trace")
        prop_raw = artifact_paths.get("propagation_trace")
        if nonempty_str(exec_raw) and nonempty_str(prop_raw):
            exec_norm = str(exec_raw).strip().replace("\\", "/")
            prop_norm = str(prop_raw).strip().replace("\\", "/")
            exec_suffix = Path(exec_norm).suffix.lower()
            prop_suffix = Path(prop_norm).suffix.lower()
            if exec_norm == prop_norm or exec_suffix != ".json" or prop_suffix != ".jsonl":
                issues.append(
                    issue(
                        "TRACE_ALIAS_CONFLICT",
                        pointer="artifact_paths",
                        message="execution_trace (.json) and propagation_trace (.jsonl) declarations conflict",
                        actual={"execution_trace": exec_norm, "propagation_trace": prop_norm},
                    )
                )
            else:
                exec_resolved, exec_iss = resolve_in_workspace(workspace, exec_norm, must_exist=False, require_file=True)
                prop_resolved, prop_iss = resolve_in_workspace(workspace, prop_norm, must_exist=False, require_file=True)

                def _has_real_trace(candidate: Path | None, path_errs: list[Issue], *, is_jsonl: bool) -> bool:
                    if path_errs or candidate is None or not candidate.is_file() or candidate.stat().st_size == 0:
                        return False
                    if not is_jsonl:
                        return True
                    import json as _json

                    lines = [ln.strip() for ln in candidate.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                    if not lines:
                        return False
                    if len(lines) == 1:
                        try:
                            row = _json.loads(lines[0])
                        except ValueError:
                            return True
                        if isinstance(row, dict) and row.get("edge_id") == "causal:example-increases-target":
                            return False
                    return True

                if _has_real_trace(exec_resolved, exec_iss, is_jsonl=False) and _has_real_trace(
                    prop_resolved, prop_iss, is_jsonl=True
                ):
                    issues.append(
                        issue(
                            "TRACE_ALIAS_CONFLICT",
                            pointer="artifact_paths",
                            message="both execution_trace and propagation_trace point to populated trace files",
                            actual={"execution_trace": exec_norm, "propagation_trace": prop_norm},
                        )
                    )
    for key, rel in artifact_paths.items():
        if not isinstance(rel, str):
            issues.append(issue("TYPE", pointer=f"artifact_paths.{key}", message="path must be string"))
            continue
        path_issues = validate_relative_artifact_path(rel, artifact=f"artifact_paths.{key}")
        issues.extend(path_issues)
        if not path_issues:
            _, res_issues = resolve_in_workspace(workspace, rel, must_exist=False, require_file=False)
            issues.extend(res_issues)
    execution = manifest.get("execution")
    d_research = execution.get("d_research") if isinstance(execution, dict) else None
    research_status = d_research.get("status") if isinstance(d_research, dict) else None
    control = execution.get("research_control") if isinstance(execution, dict) else None
    offline_local_import = (
        isinstance(execution, dict) and isinstance(control, dict)
        and control.get("offline_provisional") is True
        and isinstance(d_research, dict) and d_research.get("invoked") is False
        and research_status == "unavailable"
        and execution.get("research_quality") == "limited"
        and nonempty_str(artifact_paths.get("research_import_receipt"))
        and nonempty_str(artifact_paths.get("evidence_provenance"))
    )
    if (
        isinstance(d_research, dict)
        and isinstance(research_status, str)
        and (research_status in {"imported", "verified"} or offline_local_import)
    ):
        ledger_relative = d_research.get("ledger_ref")
        if not nonempty_str(ledger_relative):
            issues.append(
                issue(
                    "MISSING_FIELD",
                    pointer="execution.d_research.ledger_ref",
                    message=f"{research_status} D Research requires a preserved ledger",
                )
            )
        else:
            ledger_path_issues = validate_relative_artifact_path(
                str(ledger_relative),
                artifact="execution.d_research.ledger_ref",
            )
            issues.extend(ledger_path_issues)
            if not ledger_path_issues:
                _, ledger_issues = resolve_in_workspace(
                    workspace,
                    str(ledger_relative),
                    must_exist=True,
                    require_file=True,
                )
                issues.extend(ledger_issues)
        receipt_relative = artifact_paths.get("research_import_receipt")
        if not nonempty_str(receipt_relative):
            issues.append(
                issue(
                    "MISSING_FIELD",
                    pointer="artifact_paths.research_import_receipt",
                    message=f"{research_status} D Research requires an import receipt",
                )
            )
        else:
            _, receipt_issues = resolve_in_workspace(
                workspace,
                str(receipt_relative),
                must_exist=True,
                require_file=True,
            )
            issues.extend(receipt_issues)
    provenance_relative = artifact_paths.get("evidence_provenance")
    if provenance_relative is not None:
        provenance_path, provenance_issues = resolve_in_workspace(
            workspace, str(provenance_relative), must_exist=True, require_file=True,
        )
        issues.extend(provenance_issues)
        if provenance_path is not None:
            provenance, load_issues = load_json_secure(provenance_path)
            issues.extend(load_issues)
            if not isinstance(provenance, dict) or provenance.get("contract_version") != "aleph.evidence-provenance/v1":
                issues.append(issue("C01_GROUNDING", pointer="artifact_paths.evidence_provenance",
                                    message="invalid evidence provenance artifact"))
            else:
                receipt_ref = artifact_paths.get("research_import_receipt")
                receipt_path, receipt_path_issues = resolve_in_workspace(
                    workspace, str(receipt_ref or ""), must_exist=True, require_file=True,
                )
                issues.extend(receipt_path_issues)
                if receipt_path is not None:
                    receipt, receipt_load_issues = load_json_secure(receipt_path)
                    issues.extend(receipt_load_issues)
                    if (not isinstance(receipt, dict)
                            or receipt.get("evidence_provenance_ref") != provenance_relative
                            or receipt.get("evidence_provenance_sha256") != sha256_file(provenance_path)):
                        issues.append(issue("C01_GROUNDING", pointer="artifact_paths.evidence_provenance",
                                            message="evidence provenance receipt binding mismatch"))
                    if offline_local_import and isinstance(d_research, dict) and isinstance(receipt, dict):
                        # Validate local provenance integrity without claiming
                        # source verification or invoking D Research.
                        ledger_ref = d_research.get("ledger_ref")
                        ledger, ledger_issues = resolve_in_workspace(
                            workspace, str(ledger_ref or ""), must_exist=True, require_file=True,
                        )
                        issues.extend(ledger_issues)
                        if ledger is not None:
                            digest = sha256_file(ledger)
                            if (receipt.get("ledger_ref") != ledger_ref
                                or receipt.get("raw_sha256") != digest
                                or provenance.get("ledger_sha256") != "sha256:" + digest
                                or receipt.get("receipt_hash") != canonical_hash({
                                    k: v for k, v in receipt.items() if k != "receipt_hash"
                                })):
                                issues.append(issue("C01_GROUNDING", pointer="artifact_paths.evidence_provenance",
                                                    message="offline local import ledger or receipt digest mismatch"))
    return _check("paths", issues)


def _reject_nested_manifest(manifest: dict[str, Any], issues: list[Issue]) -> None:
    """AC2: every nested object forbids unknown fields."""
    change = manifest.get("change_point")
    if isinstance(change, dict):
        reject_unknown_fields(change, CHANGE_POINT_FIELDS, "manifest.change_point", issues)
    frame = manifest.get("temporal_frame")
    if isinstance(frame, dict):
        reject_unknown_fields(frame, TEMPORAL_FRAME_FIELDS, "manifest.temporal_frame", issues)
    scope = manifest.get("scope")
    if isinstance(scope, dict):
        reject_unknown_fields(scope, SCOPE_FIELDS, "manifest.scope", issues)
    assumptions = manifest.get("assumptions")
    if isinstance(assumptions, list):
        for index, assumption in enumerate(assumptions):
            if isinstance(assumption, dict):
                reject_unknown_fields(
                    assumption, ASSUMPTION_FIELDS, f"manifest.assumptions[{index}]", issues
                )
    migration = manifest.get("migration")
    if isinstance(migration, dict):
        reject_unknown_fields(migration, MIGRATION_FIELDS, "manifest.migration", issues)
    engine_config = manifest.get("engine_config")
    if isinstance(engine_config, dict):
        reject_unknown_fields(engine_config, ENGINE_CONFIG_FIELDS, "manifest.engine_config", issues)
    execution = manifest.get("execution")
    if not isinstance(execution, dict):
        return
    reject_unknown_fields(execution, EXECUTION_FIELDS, "manifest.execution", issues)
    adaptive = execution.get("adaptive_scope")
    if isinstance(adaptive, dict):
        reject_unknown_fields(adaptive, ADAPTIVE_SCOPE_FIELDS, "manifest.execution.adaptive_scope", issues)
        dims = adaptive.get("dimensions")
        if isinstance(dims, dict):
            # dimensions keys must be exactly the seven complexity dimensions
            for key in sorted(set(dims) - COMPLEXITY_DIMENSIONS):
                issues.append(
                    issue(
                        "UNKNOWN_FIELD",
                        pointer=f"manifest.execution.adaptive_scope.dimensions.{key}",
                        message="unknown field refused",
                        actual=key,
                    )
                )
        decomp = adaptive.get("decomposition")
        if isinstance(decomp, dict):
            reject_unknown_fields(decomp, DECOMPOSITION_FIELDS, "manifest.execution.adaptive_scope.decomposition", issues)
    control = execution.get("research_control")
    if isinstance(control, dict):
        reject_unknown_fields(control, RESEARCH_CONTROL_FIELDS, "manifest.execution.research_control", issues)
    d_research = execution.get("d_research")
    if isinstance(d_research, dict):
        reject_unknown_fields(d_research, D_RESEARCH_FIELDS, "manifest.execution.d_research", issues)
    subagents = execution.get("subagents")
    if isinstance(subagents, dict):
        reject_unknown_fields(subagents, SUBAGENTS_FIELDS, "manifest.execution.subagents", issues)
    checkpoints = execution.get("checkpoints")
    if isinstance(checkpoints, dict):
        reject_unknown_fields(checkpoints, CHECKPOINT_FIELDS, "manifest.execution.checkpoints", issues)
    artifact_index = manifest.get("artifact_index")
    if isinstance(artifact_index, list):
        for idx, entry in enumerate(artifact_index):
            if isinstance(entry, dict):
                reject_unknown_fields(entry, ARTIFACT_INDEX_FIELDS, f"manifest.artifact_index[{idx}]", issues)
    for key in ("validation_receipt", "quality_receipt"):
        ref = manifest.get(key)
        if isinstance(ref, dict):
            reject_unknown_fields(ref, RECEIPT_REFERENCE_FIELDS, f"manifest.{key}", issues)
    finalization = manifest.get("finalization")
    if isinstance(finalization, dict):
        reject_unknown_fields(finalization, FINALIZATION_FIELDS, "manifest.finalization", issues)


def _require_fields(
    value: dict[str, Any], fields: set[str] | frozenset[str] | tuple[str, ...], pointer: str, issues: list[Issue]
) -> None:
    for field in fields:
        if field not in value:
            issues.append(
                issue(
                    "MISSING_FIELD",
                    pointer=f"{pointer}.{field}" if pointer else field,
                    message="required by schema 2.0.0",
                )
            )


def _validate_string_array(value: Any, pointer: str, issues: list[Issue], *, nonempty: bool = False) -> None:
    if not isinstance(value, list) or (nonempty and not value) or not all(nonempty_str(item) for item in value):
        issues.append(issue("TYPE", pointer=pointer, message="must be a string array"))


def _validate_v2_manifest_contract(manifest: dict[str, Any], issues: list[Issue]) -> None:
    """Enforce the published simulation-manifest JSON Schema contract."""
    _require_fields(
        manifest,
        (
            "schema_version",
            "simulation_id",
            "created_at",
            "status",
            "likelihood_mode",
            "simulation_mode",
            "change_point",
            "temporal_frame",
            "scope",
            "execution",
            "assumptions",
            "artifact_paths",
        ),
        "",
        issues,
    )
    simulation_id = manifest.get("simulation_id")
    if not isinstance(simulation_id, str) or re.match(r"^sim[-:]", simulation_id) is None:
        issues.append(issue("SCHEMA", pointer="simulation_id", expected="^sim[-:]", actual=simulation_id))
    status = manifest.get("status")
    if not isinstance(status, str) or status not in {"draft", "complete", "completed"}:
        issues.append(issue("ENUM", pointer="status", actual=manifest.get("status")))
    assurance = manifest.get("assurance_tier")
    if assurance is not None and (
        not isinstance(assurance, str) or assurance not in ASSURANCE_TIER
    ):
        issues.append(issue("ENUM", pointer="assurance_tier", actual=assurance))

    artifact_paths = manifest.get("artifact_paths")
    if isinstance(artifact_paths, dict):
        for field, value in artifact_paths.items():
            if not nonempty_str(value):
                issues.append(
                    issue(
                        "TYPE",
                        pointer=f"artifact_paths.{field}",
                        message="must be a non-empty string",
                    )
                )

    change = manifest.get("change_point")
    if isinstance(change, dict):
        _require_fields(
            change,
            ("type", "target", "description", "magnitude", "time", "location", "assumption_ref"),
            "change_point",
            issues,
        )
        for field in ("type", "target", "description", "location"):
            if not nonempty_str(change.get(field)):
                issues.append(issue("TYPE", pointer=f"change_point.{field}", message="must be non-empty string"))
        if "magnitude" in change:
            refuse_string_number(change.get("magnitude"), "change_point.magnitude", issues)
        if "value" in change:
            refuse_string_number(change.get("value"), "change_point.value", issues)
        if "op" in change and change.get("op") not in {"set", "add", "multiply"}:
            issues.append(issue("ENUM", pointer="change_point.op", actual=change.get("op")))
        for field in ("start_tick", "end_tick"):
            tick = change.get(field)
            if field == "end_tick" and tick is None:
                continue
            if field in change and (
                not isinstance(tick, int) or isinstance(tick, bool) or tick < 0
            ):
                issues.append(
                    issue(
                        "TYPE",
                        pointer=f"change_point.{field}",
                        message="must be a non-negative integer",
                    )
                )
        if (
            isinstance(change.get("start_tick", 0), int)
            and not isinstance(change.get("start_tick", 0), bool)
            and isinstance(change.get("end_tick"), int)
            and not isinstance(change.get("end_tick"), bool)
            and change["end_tick"] < change.get("start_tick", 0)
        ):
            issues.append(
                issue(
                    "RANGE",
                    pointer="change_point.end_tick",
                    message="must be at least start_tick",
                )
            )
        release_policy = change.get("release_policy")
        if release_policy is not None and release_policy not in {"retain", "reset_baseline"}:
            issues.append(
                issue("ENUM", pointer="change_point.release_policy", actual=release_policy)
            )
        if release_policy == "reset_baseline" and change.get("op") != "set":
            issues.append(
                issue(
                    "SCHEMA",
                    pointer="change_point.release_policy",
                    message="reset_baseline requires op=set",
                )
            )
        if parse_time(change.get("time")) is None:
            issues.append(issue("TEMPORAL_FRAME", pointer="change_point.time", message="must be valid ISO date/time"))
        assumption_ref = change.get("assumption_ref")
        if not isinstance(assumption_ref, str) or not assumption_ref.startswith("assumption:"):
            issues.append(
                issue(
                    "SCHEMA",
                    pointer="change_point.assumption_ref",
                    expected="^assumption:",
                    actual=assumption_ref,
                )
            )

    frame = manifest.get("temporal_frame")
    if isinstance(frame, dict):
        _require_fields(
            frame,
            ("mode", "observation_cutoff", "simulation_start", "simulation_end", "future_projection"),
            "temporal_frame",
            issues,
        )
        if "calibration_strategy" in frame and not nonempty_str(frame.get("calibration_strategy")):
            issues.append(issue("TYPE", pointer="temporal_frame.calibration_strategy", message="must be string"))
        if "monitoring_indicators" in frame:
            _validate_string_array(frame.get("monitoring_indicators"), "temporal_frame.monitoring_indicators", issues)

    execution = manifest.get("execution")
    if isinstance(execution, dict):
        _require_fields(
            execution,
            ("adaptive_scope", "research_quality", "research_control", "d_research", "subagents", "checkpoints"),
            "execution",
            issues,
        )
        adaptive = execution.get("adaptive_scope")
        if isinstance(adaptive, dict):
            _require_fields(
                adaptive,
                ("assessed", "overall_complexity", "dimensions", "rationale", "decomposition"),
                "execution.adaptive_scope",
                issues,
            )
            if not is_bool(adaptive.get("assessed")):
                issues.append(issue("TYPE", pointer="execution.adaptive_scope.assessed", message="must be boolean"))
            if not nonempty_str(adaptive.get("rationale")):
                issues.append(issue("TYPE", pointer="execution.adaptive_scope.rationale", message="must be string"))
            decomposition = adaptive.get("decomposition")
            if isinstance(decomposition, dict):
                _require_fields(
                    decomposition,
                    ("subquestions", "critical_paths", "research_waves_completed"),
                    "execution.adaptive_scope.decomposition",
                    issues,
                )
                for field in ("subquestions", "critical_paths"):
                    _validate_string_array(
                        decomposition.get(field), f"execution.adaptive_scope.decomposition.{field}", issues
                    )
                waves = decomposition.get("research_waves_completed")
                if not isinstance(waves, int) or isinstance(waves, bool) or waves < 0:
                    issues.append(
                        issue(
                            "TYPE",
                            pointer="execution.adaptive_scope.decomposition.research_waves_completed",
                            message="must be a non-negative integer",
                        )
                    )
            elif "decomposition" in adaptive:
                issues.append(issue("TYPE", pointer="execution.adaptive_scope.decomposition", message="must be object"))

        control = execution.get("research_control")
        if isinstance(control, dict):
            _require_fields(
                control,
                ("policy", "sources_examined", "saturation_reached", "unresolved_critical_gaps"),
                "execution.research_control",
                issues,
            )
            sources = control.get("sources_examined")
            if not isinstance(sources, int) or isinstance(sources, bool) or sources < 0:
                issues.append(
                    issue(
                        "TYPE",
                        pointer="execution.research_control.sources_examined",
                        message="must be a non-negative integer",
                    )
                )
            if not is_bool(control.get("saturation_reached")):
                issues.append(issue("TYPE", pointer="execution.research_control.saturation_reached", message="must be boolean"))
            _validate_string_array(
                control.get("unresolved_critical_gaps"),
                "execution.research_control.unresolved_critical_gaps",
                issues,
            )
            if "next_wave_queue" in control:
                _validate_string_array(
                    control.get("next_wave_queue"),
                    "execution.research_control.next_wave_queue",
                    issues,
                )
            if "consecutive_no_new_material_claims" in control:
                count = control.get("consecutive_no_new_material_claims")
                if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                    issues.append(
                        issue(
                            "TYPE",
                            pointer="execution.research_control.consecutive_no_new_material_claims",
                            message="must be a non-negative integer",
                        )
                    )
            if "stop_reason" in control and not isinstance(control.get("stop_reason"), str):
                issues.append(issue("TYPE", pointer="execution.research_control.stop_reason", message="must be string"))

        d_research = execution.get("d_research")
        if isinstance(d_research, dict):
            _require_fields(d_research, ("status", "invoked"), "execution.d_research", issues)
            d_research_status = d_research.get("status")
            if not isinstance(d_research_status, str) or d_research_status not in {
                "unknown",
                "unavailable",
                "incompatible",
                "available",
                "imported",
                "verified",
            }:
                issues.append(
                    issue(
                        "ENUM",
                        pointer="execution.d_research.status",
                        message="invalid D Research status",
                        actual=d_research.get("status"),
                    )
                )
            if not is_bool(d_research.get("invoked")):
                issues.append(issue("TYPE", pointer="execution.d_research.invoked", message="must be boolean"))
            if "package_major" in d_research:
                major = d_research.get("package_major")
                if not isinstance(major, int) or isinstance(major, bool) or major < 1:
                    issues.append(issue("TYPE", pointer="execution.d_research.package_major", message="must be positive integer"))
            for field in ("path", "ledger_ref"):
                if field in d_research and not isinstance(d_research.get(field), str):
                    issues.append(issue("TYPE", pointer=f"execution.d_research.{field}", message="must be string"))
        elif "d_research" in execution:
            issues.append(issue("TYPE", pointer="execution.d_research", message="must be object"))

        subagents = execution.get("subagents")
        if isinstance(subagents, dict):
            _require_fields(subagents, ("status",), "execution.subagents", issues)
            if not nonempty_str(subagents.get("status")):
                issues.append(issue("TYPE", pointer="execution.subagents.status", message="must be string"))
            if "tool" in subagents and subagents.get("tool") is not None and not isinstance(subagents.get("tool"), str):
                issues.append(issue("TYPE", pointer="execution.subagents.tool", message="must be string or null"))
            for field in ("detection_method", "fallback_reason"):
                if field in subagents and not isinstance(subagents.get(field), str):
                    issues.append(issue("TYPE", pointer=f"execution.subagents.{field}", message="must be string"))
        elif "subagents" in execution:
            issues.append(issue("TYPE", pointer="execution.subagents", message="must be object"))

        checkpoints = execution.get("checkpoints")
        if isinstance(checkpoints, dict):
            _require_fields(checkpoints, CHECKPOINT_FIELDS, "execution.checkpoints", issues)
            for field in CHECKPOINT_FIELDS & set(checkpoints):
                if not is_bool(checkpoints.get(field)):
                    issues.append(issue("TYPE", pointer=f"execution.checkpoints.{field}", message="must be boolean"))

        checkpoint_audit = execution.get("checkpoint_audit")
        if checkpoint_audit is not None:
            if not isinstance(checkpoint_audit, dict):
                issues.append(issue("TYPE", pointer="execution.checkpoint_audit", message="must be object"))
            else:
                for cp_name, entry in checkpoint_audit.items():
                    if cp_name not in CHECKPOINT_FIELDS:
                        issues.append(
                            issue(
                                "UNKNOWN_FIELD",
                                pointer=f"execution.checkpoint_audit.{cp_name}",
                                message="unknown checkpoint name",
                                actual=cp_name,
                            )
                        )
                        continue
                    if not isinstance(entry, dict):
                        issues.append(issue("TYPE", pointer=f"execution.checkpoint_audit.{cp_name}", message="must be object"))
                        continue
                    reject_unknown_fields(entry, CHECKPOINT_AUDIT_ENTRY_FIELDS, f"execution.checkpoint_audit.{cp_name}", issues)
                    if not is_bool(entry.get("applicable")):
                        issues.append(issue("TYPE", pointer=f"execution.checkpoint_audit.{cp_name}.applicable", message="must be boolean"))
                    if entry.get("status") not in {"verified", "not_applicable", "incomplete"}:
                        issues.append(issue("ENUM", pointer=f"execution.checkpoint_audit.{cp_name}.status", actual=entry.get("status")))
                    if not nonempty_str(entry.get("reason")):
                        issues.append(issue("MISSING_FIELD", pointer=f"execution.checkpoint_audit.{cp_name}.reason", message="required non-empty reason"))
                    if "artifacts" in entry and (
                        not isinstance(entry.get("artifacts"), list)
                        or not all(isinstance(a, str) for a in entry["artifacts"])
                    ):
                        issues.append(issue("TYPE", pointer=f"execution.checkpoint_audit.{cp_name}.artifacts", message="must be array of strings"))

    migration = manifest.get("migration")
    if isinstance(migration, dict):
        _require_fields(migration, MIGRATION_FIELDS, "migration", issues)
        for field in ("source_schema_version", "target_schema_version"):
            if not nonempty_str(migration.get(field)):
                issues.append(issue("TYPE", pointer=f"migration.{field}", message="must be string"))
        if migration.get("target_schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            issues.append(
                issue(
                    "SCHEMA",
                    pointer="migration.target_schema_version",
                    expected=list(SUPPORTED_SCHEMA_VERSIONS),
                    actual=migration.get("target_schema_version"),
                )
            )
        digest = migration.get("source_digest")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            issues.append(issue("SCHEMA", pointer="migration.source_digest", message="must be SHA-256"))
        _validate_string_array(migration.get("transforms"), "migration.transforms", issues)
        unresolved = migration.get("unresolved_fields")
        if not isinstance(unresolved, list) or not all(isinstance(item, dict) for item in unresolved):
            issues.append(issue("TYPE", pointer="migration.unresolved_fields", message="must be an object array"))
    elif migration is not None:
        issues.append(issue("TYPE", pointer="migration", message="must be object"))

    if "active_contexts" in manifest:
        _validate_string_array(manifest.get("active_contexts"), "active_contexts", issues)

    artifact_index = manifest.get("artifact_index")
    if artifact_index is not None:
        if not isinstance(artifact_index, list):
            issues.append(issue("TYPE", pointer="artifact_index", message="must be array"))
        else:
            for index, entry in enumerate(artifact_index):
                pointer = f"artifact_index/{index}"
                if not isinstance(entry, dict):
                    issues.append(issue("TYPE", pointer=pointer, message="must be object"))
                    continue
                _require_fields(entry, ARTIFACT_INDEX_FIELDS, pointer, issues)
                for field in ("path", "media_type"):
                    if not nonempty_str(entry.get(field)):
                        issues.append(issue("TYPE", pointer=f"{pointer}/{field}", message="must be string"))
                size = entry.get("size")
                if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                    issues.append(issue("TYPE", pointer=f"{pointer}/size", message="must be non-negative integer"))
                digest = entry.get("sha256")
                if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                    issues.append(issue("SCHEMA", pointer=f"{pointer}/sha256", message="must be SHA-256"))
                hash_scope = entry.get("hash_scope")
                if not isinstance(hash_scope, str) or hash_scope not in {"full_file", "manifest_input_contract"}:
                    issues.append(issue("ENUM", pointer=f"{pointer}/hash_scope", actual=entry.get("hash_scope")))

    for field in ("validation_receipt", "quality_receipt"):
        receipt = manifest.get(field)
        if receipt is None:
            continue
        if not isinstance(receipt, dict):
            issues.append(issue("TYPE", pointer=field, message="must be object"))
            continue
        _require_fields(receipt, ("path", "sha256"), field, issues)
        if not nonempty_str(receipt.get("path")):
            issues.append(issue("TYPE", pointer=f"{field}.path", message="must be string"))
        digest = receipt.get("sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            issues.append(issue("SCHEMA", pointer=f"{field}.sha256", message="must be SHA-256"))

    finalization = manifest.get("finalization")
    if isinstance(finalization, dict):
        _require_fields(finalization, ("status", "committed_at", "transaction_id"), "finalization", issues)
        if finalization.get("status") != "committed":
            issues.append(issue("ENUM", pointer="finalization.status", actual=finalization.get("status")))
        if parse_time(finalization.get("committed_at")) is None:
            issues.append(issue("TEMPORAL_FRAME", pointer="finalization.committed_at", message="must be date-time"))
        if not nonempty_str(finalization.get("transaction_id")):
            issues.append(issue("TYPE", pointer="finalization.transaction_id", message="must be string"))
    elif finalization is not None:
        issues.append(issue("TYPE", pointer="finalization", message="must be object"))

    engine_config = manifest.get("engine_config")
    if engine_config is not None:
        if not isinstance(engine_config, dict):
            issues.append(issue("TYPE", pointer="engine_config", message="must be object"))
        else:
            if "timestep" in engine_config:
                ts = engine_config.get("timestep")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    num_ts = refuse_string_number(ts, "engine_config.timestep", issues)
                    if num_ts is not None and num_ts <= 0:
                        issues.append(issue("RANGE", pointer="engine_config.timestep", message="must be positive", actual=ts))
                elif isinstance(ts, str):
                    if parse_timestep_seconds(ts) is None:
                        issues.append(issue("TEMPORAL_FRAME", pointer="engine_config.timestep", message="invalid timestep duration", actual=ts))
                else:
                    issues.append(issue("TYPE", pointer="engine_config.timestep", message="must be positive number or duration string"))
            if "scc_solver" in engine_config:
                solver = engine_config.get("scc_solver")
                if not isinstance(solver, str) or solver not in {"jacobi", "linear_auto", "bounded_affine"}:
                    issues.append(issue("ENUM", pointer="engine_config.scc_solver", expected=["jacobi", "linear_auto", "bounded_affine"], actual=solver))
            for int_field in ("jacobi_max_iter", "max_events"):
                if int_field in engine_config:
                    val = engine_config.get(int_field)
                    if not isinstance(val, int) or isinstance(val, bool) or val < 1:
                        issues.append(issue("RANGE", pointer=f"engine_config.{int_field}", message="must be integer >= 1", actual=val))
            for pos_field in ("jacobi_abs_tol", "divergence_threshold"):
                if pos_field in engine_config:
                    num = refuse_string_number(engine_config.get(pos_field), f"engine_config.{pos_field}", issues)
                    if num is not None and num <= 0:
                        issues.append(issue("RANGE", pointer=f"engine_config.{pos_field}", message="must be > 0", actual=num))
            if "jacobi_rel_tol" in engine_config:
                num = refuse_string_number(engine_config.get("jacobi_rel_tol"), "engine_config.jacobi_rel_tol", issues)
                if num is not None and num < 0:
                    issues.append(issue("RANGE", pointer="engine_config.jacobi_rel_tol", message="must be >= 0", actual=num))
            if "jacobi_relax" in engine_config:
                num = refuse_string_number(engine_config.get("jacobi_relax"), "engine_config.jacobi_relax", issues)
                if num is not None and not (0.0 < num <= 1.0):
                    issues.append(issue("RANGE", pointer="engine_config.jacobi_relax", message="must be in (0, 1]", actual=num))

    if "stochastic_shocks" in manifest and manifest.get("stochastic_shocks") is not None:
        _validate_stochastic_shocks(manifest.get("stochastic_shocks"), issues, node_ids=None)


def _validate_gate_object(
    gate: Any,
    pointer: str,
    issues: list[Issue],
    node_ids: set[str] | None = None,
) -> None:
    if not isinstance(gate, dict):
        issues.append(issue("TYPE", pointer=pointer, message="gate must be object"))
        return
    reject_unknown_fields(gate, GATE_FIELDS, pointer, issues)
    gate_op = gate.get("op")
    if not isinstance(gate_op, str) or gate_op not in GATE_OPS:
        issues.append(issue("ENUM", pointer=f"{pointer}/op", message="must be all, any, or veto", actual=gate_op))
    conditions = gate.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        issues.append(issue("MISSING_FIELD", pointer=f"{pointer}/conditions", message="requires non-empty conditions list"))
        return
    for ci, cond in enumerate(conditions):
        cp = f"{pointer}/conditions/{ci}"
        if not isinstance(cond, dict):
            issues.append(issue("TYPE", pointer=cp, message="gate condition must be object"))
            continue
        reject_unknown_fields(cond, GATE_CONDITION_FIELDS, cp, issues)
        cnode = cond.get("node")
        if not nonempty_str(cnode):
            issues.append(issue("MISSING_FIELD", pointer=f"{cp}/node", message="required"))
        elif node_ids is not None and cnode not in node_ids:
            issues.append(issue("UNKNOWN_REF", pointer=f"{cp}/node", actual=cnode))
        cop = cond.get("op")
        if not isinstance(cop, str) or cop not in GATE_COMPARE_OPS:
            issues.append(issue("ENUM", pointer=f"{cp}/op", message="must be gt, gte, lt, or lte", actual=cop))
        if "value" not in cond:
            issues.append(issue("MISSING_FIELD", pointer=f"{cp}/value", message="required"))
        else:
            refuse_string_number(cond.get("value"), f"{cp}/value", issues)


def _validate_stochastic_shocks(
    raw_shocks: Any,
    issues: list[Issue],
    node_ids: set[str] | None = None,
) -> None:
    if not isinstance(raw_shocks, list):
        issues.append(issue("TYPE", pointer="stochastic_shocks", message="must be array"))
        return
    seen_ids: set[str] = set()
    allowed_shock_fields = frozenset(
        {
            "id",
            "target",
            "op",
            "probability_per_tick",
            "magnitude",
            "start_tick",
            "end_tick",
            "duration_ticks",
            "gate",
            "hazard_driver",
        }
    )
    allowed_hd_fields = frozenset({"node", "threshold", "slope", "max_probability"})
    for idx, raw in enumerate(raw_shocks):
        p = f"stochastic_shocks/{idx}"
        if not isinstance(raw, dict):
            issues.append(issue("TYPE", pointer=p, message="must be object"))
            continue
        reject_unknown_fields(raw, allowed_shock_fields, p, issues)
        shock_id = raw.get("id")
        if not nonempty_str(shock_id):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/id", message="required"))
        elif str(shock_id) in seen_ids:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/id", actual=shock_id))
        else:
            seen_ids.add(str(shock_id))
        target = raw.get("target")
        if not nonempty_str(target):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/target", message="required"))
        elif node_ids is not None and target not in node_ids:
            issues.append(issue("UNKNOWN_REF", pointer=f"{p}/target", actual=target))
        op = raw.get("op")
        if not isinstance(op, str) or op not in INTERVENTION_OPS:
            issues.append(issue("ENUM", pointer=f"{p}/op", message="must be set, add, or multiply", actual=op))
        prob = refuse_string_number(raw.get("probability_per_tick"), f"{p}/probability_per_tick", issues)
        if prob is not None and not 0.0 <= prob <= 1.0:
            issues.append(issue("RANGE", pointer=f"{p}/probability_per_tick", message="must be in [0, 1]", actual=prob))
        if "magnitude" not in raw:
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/magnitude", message="required"))
        else:
            _validate_scalar_spec(raw.get("magnitude"), f"{p}/magnitude", issues)
        start_tick = raw.get("start_tick", 0)
        if not isinstance(start_tick, int) or isinstance(start_tick, bool) or start_tick < 0:
            issues.append(issue("RANGE", pointer=f"{p}/start_tick", message="must be integer >= 0", actual=start_tick))
        if "end_tick" in raw and raw.get("end_tick") is not None:
            end_tick = raw.get("end_tick")
            if (
                not isinstance(end_tick, int)
                or isinstance(end_tick, bool)
                or (isinstance(start_tick, int) and not isinstance(start_tick, bool) and end_tick <= start_tick)
            ):
                issues.append(issue("RANGE", pointer=f"{p}/end_tick", message="must be null or integer > start_tick", actual=end_tick))
        if "duration_ticks" in raw and raw.get("duration_ticks") is not None:
            dur = raw.get("duration_ticks")
            if not isinstance(dur, int) or isinstance(dur, bool) or dur < 1:
                issues.append(issue("RANGE", pointer=f"{p}/duration_ticks", message="must be integer >= 1", actual=dur))
        if "gate" in raw and raw.get("gate") is not None:
            _validate_gate_object(raw.get("gate"), f"{p}/gate", issues, node_ids=node_ids)
        if "hazard_driver" in raw and raw.get("hazard_driver") is not None:
            hd = raw.get("hazard_driver")
            hdp = f"{p}/hazard_driver"
            if not isinstance(hd, dict):
                issues.append(issue("TYPE", pointer=hdp, message="hazard_driver must be object"))
            else:
                reject_unknown_fields(hd, allowed_hd_fields, hdp, issues)
                hd_node = hd.get("node")
                if not nonempty_str(hd_node):
                    issues.append(issue("MISSING_FIELD", pointer=f"{hdp}/node", message="required"))
                elif node_ids is not None and hd_node not in node_ids:
                    issues.append(issue("UNKNOWN_REF", pointer=f"{hdp}/node", actual=hd_node))
                if "threshold" not in hd:
                    issues.append(issue("MISSING_FIELD", pointer=f"{hdp}/threshold", message="required"))
                else:
                    refuse_string_number(hd.get("threshold"), f"{hdp}/threshold", issues)
                if "slope" not in hd:
                    issues.append(issue("MISSING_FIELD", pointer=f"{hdp}/slope", message="required"))
                else:
                    slope_val = refuse_string_number(hd.get("slope"), f"{hdp}/slope", issues)
                    if slope_val is not None and slope_val < 0.0:
                        issues.append(issue("RANGE", pointer=f"{hdp}/slope", message="must be >= 0", actual=slope_val))
                if "max_probability" in hd:
                    mp = refuse_string_number(hd.get("max_probability"), f"{hdp}/max_probability", issues)
                    if mp is not None and not 0.0 <= mp <= 1.0:
                        issues.append(issue("RANGE", pointer=f"{hdp}/max_probability", message="must be in [0, 1]", actual=mp))


def _validate_stochastic_shocks_refs(
    raw_shocks: Any,
    node_ids: set[str],
    issues: list[Issue],
) -> None:
    if not isinstance(raw_shocks, list):
        return
    for idx, raw in enumerate(raw_shocks):
        if not isinstance(raw, dict):
            continue
        p = f"stochastic_shocks/{idx}"
        target = raw.get("target")
        if nonempty_str(target) and target not in node_ids:
            issues.append(issue("UNKNOWN_REF", pointer=f"{p}/target", actual=target))
        gate = raw.get("gate")
        if isinstance(gate, dict) and isinstance(gate.get("conditions"), list):
            for ci, cond in enumerate(gate["conditions"]):
                if isinstance(cond, dict):
                    cnode = cond.get("node")
                    if nonempty_str(cnode) and cnode not in node_ids:
                        issues.append(issue("UNKNOWN_REF", pointer=f"{p}/gate/conditions/{ci}/node", actual=cnode))
        hd = raw.get("hazard_driver")
        if isinstance(hd, dict):
            hd_node = hd.get("node")
            if nonempty_str(hd_node) and hd_node not in node_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/hazard_driver/node", actual=hd_node))


def validate_manifest_core(manifest: dict[str, Any], mode: str) -> CheckResult:
    issues: list[Issue] = []
    reject_unknown_fields(manifest, KNOWN_MANIFEST_FIELDS, "manifest", issues)
    _reject_nested_manifest(manifest, issues)
    version = manifest.get("schema_version")
    if not isinstance(version, str) or version not in {*SUPPORTED_SCHEMA_VERSIONS, "1.2.0", "1.1.0"}:
        issues.append(issue("SCHEMA", pointer="schema_version", message=f"unsupported {version}", expected=list(SUPPORTED_SCHEMA_VERSIONS)))
    if version in SUPPORTED_SCHEMA_VERSIONS:
        _validate_v2_manifest_contract(manifest, issues)
    for field in ["simulation_id", "created_at", "status", "change_point", "temporal_frame", "scope", "execution", "artifact_paths"]:
        if field not in manifest:
            issues.append(issue("MISSING_FIELD", pointer=field, message="required"))
    for field in ("simulation_id", "created_at", "status"):
        if field in manifest and not nonempty_str(manifest.get(field)):
            issues.append(issue("TYPE", pointer=field, message="must be non-empty string"))
    if parse_time(manifest.get("created_at")) is None:
        issues.append(issue("TEMPORAL_FRAME", pointer="created_at", message="must be a valid ISO date/time"))
    for field in ("change_point", "temporal_frame", "scope", "execution", "artifact_paths"):
        if field in manifest and not isinstance(manifest.get(field), dict):
            issues.append(issue("TYPE", pointer=field, message="must be object"))
    manifest_status = manifest.get("status")
    if mode == "final" and (
        not isinstance(manifest_status, str)
        or manifest_status not in {"complete", "completed"}
    ):
        issues.append(issue("INCOMPLETE", pointer="status", message="final requires complete/completed"))

    if version in SUPPORTED_SCHEMA_VERSIONS:
        assumptions = manifest.get("assumptions")
        assumption_ids: set[str] = set()
        if not isinstance(assumptions, list) or not assumptions:
            issues.append(issue("MISSING_FIELD", pointer="assumptions", message="requires assumption records"))
        else:
            for index, raw in enumerate(assumptions):
                pointer = f"assumptions/{index}"
                if not isinstance(raw, dict):
                    issues.append(issue("TYPE", pointer=pointer, message="assumption must be object"))
                    continue
                assumption_id = raw.get("id")
                if not has_id_prefix(assumption_id, "assumption"):
                    issues.append(issue("SCHEMA", pointer=f"{pointer}/id", actual=assumption_id))
                elif str(assumption_id) in assumption_ids:
                    issues.append(issue("DUPLICATE_ID", pointer=f"{pointer}/id", actual=assumption_id))
                else:
                    assumption_ids.add(str(assumption_id))
                if not nonempty_str(raw.get("statement")):
                    issues.append(issue("MISSING_FIELD", pointer=f"{pointer}/statement", message="required"))
        change_point = manifest.get("change_point")
        assumption_ref = change_point.get("assumption_ref") if isinstance(change_point, dict) else None
        if not nonempty_str(assumption_ref) or str(assumption_ref) not in assumption_ids:
            issues.append(
                issue(
                    "UNKNOWN_REF",
                    pointer="change_point.assumption_ref",
                    actual=assumption_ref,
                    message="change point must reference a declared assumption",
                )
            )

    execution = manifest.get("execution") or {}
    if isinstance(execution, dict):
        for legacy in ["profile", "research_budget", "max_sources", "max_repair_loops", "depth"]:
            if legacy in execution:
                issues.append(issue("LEGACY_EXECUTION_CONTROL", pointer=f"execution.{legacy}", message="forbidden"))
        quality = execution.get("research_quality")
        if (
            not isinstance(quality, str)
            or quality not in {"best-available", "limited"}
        ) and not (
            mode == "draft" and quality == "unknown"
        ):
            issues.append(issue("RESEARCH_QUALITY", pointer="execution.research_quality", message="invalid", actual=quality))
        d_research = execution.get("d_research")
        is_offline_provisional = False
        control = execution.get("research_control") or {}
        if isinstance(control, dict):
            for legacy in ["max_sources", "max_repair_loops", "time_limit", "source_limit"]:
                if legacy in control:
                    issues.append(issue("LEGACY_EXECUTION_CONTROL", pointer=f"execution.research_control.{legacy}", message="forbidden"))
            if "offline_provisional" in control and not is_bool(control.get("offline_provisional")):
                issues.append(issue("TYPE", pointer="execution.research_control.offline_provisional", message="must be boolean"))
            if "offline_reason" in control and not nonempty_str(control.get("offline_reason")):
                issues.append(issue("TYPE", pointer="execution.research_control.offline_reason", message="must be non-empty string"))
            if "offline_note" in control and control.get("offline_note") is not None and not isinstance(control.get("offline_note"), str):
                issues.append(issue("TYPE", pointer="execution.research_control.offline_note", message="must be string"))
            if control.get("offline_provisional") is True:
                if not nonempty_str(control.get("offline_reason")):
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            pointer="execution.research_control.offline_reason",
                            message="offline_provisional mode requires a non-empty offline_reason",
                        )
                    )
                if not (
                    isinstance(d_research, dict)
                    and d_research.get("invoked") is False
                    and d_research.get("status") == "unavailable"
                ):
                    issues.append(
                        issue(
                            "D_RESEARCH",
                            pointer="execution.research_control.offline_provisional",
                            message="offline_provisional requires d_research.invoked=false and d_research.status='unavailable'",
                        )
                    )
                else:
                    is_offline_provisional = True
            if is_offline_provisional and mode == "final" and quality != "limited":
                issues.append(
                    issue(
                        "RESEARCH_QUALITY",
                        pointer="execution.research_quality",
                        message="offline provisional mode in final validation requires research_quality='limited'",
                        expected="limited",
                        actual=quality,
                    )
                )
            declared_tier = manifest.get("assurance_tier")
            if is_offline_provisional and isinstance(declared_tier, str) and declared_tier in {"verified", "calibrated"}:
                issues.append(
                    issue(
                        "ASSURANCE_TIER",
                        pointer="assurance_tier",
                        message="offline provisional runs cannot claim verified or calibrated assurance tier",
                        expected="limited",
                        actual=declared_tier,
                    )
                )
            if is_offline_provisional and mode == "final" and control.get("saturation_reached") is True:
                issues.append(
                    issue(
                        "EVIDENCE_SATURATION",
                        pointer="execution.research_control.saturation_reached",
                        message="offline provisional mode cannot claim saturation_reached=true",
                        expected=False,
                        actual=True,
                    )
                )
            elif mode == "final" and control.get("saturation_reached") is not True:
                if is_offline_provisional:
                    issues.append(
                        issue(
                            "OFFLINE_PROVISIONAL",
                            severity="warning",
                            pointer="execution.research_control",
                            message=f"offline provisional mode active: {control.get('offline_reason')}",
                        )
                    )
                else:
                    issues.append(issue("EVIDENCE_SATURATION", pointer="execution.research_control.saturation_reached", message="must be true"))
            if (
                mode != "final"
                and not is_offline_provisional
                and control.get("saturation_reached") is False
                and isinstance(declared_tier, str)
                and declared_tier in {"verified", "calibrated"}
            ):
                # An unsaturated partial keeps its raw bytes but its final-tier
                # claim is normalized: report stays non-fatal here while the
                # final-mode saturation and receipt gates remain hard.
                issues.append(
                    issue(
                        "PARTIAL_ASSURANCE_NORMALIZED",
                        severity="warning",
                        pointer="assurance_tier",
                        message="unsaturated partial cannot hold a final assurance tier; claim normalized to limited",
                        expected="limited",
                        actual=declared_tier,
                    )
                )
            if control.get("policy") != "evidence-saturation":
                issues.append(issue("EVIDENCE_SATURATION", pointer="execution.research_control.policy", message="must be evidence-saturation"))
            gaps = control.get("unresolved_critical_gaps")
            if mode == "final":
                if is_offline_provisional:
                    valid_gaps = (
                        [g for g in gaps if nonempty_str(g)]
                        if isinstance(gaps, list)
                        else []
                    )
                    if not isinstance(gaps, list) or not valid_gaps or len(valid_gaps) != len(gaps):
                        issues.append(
                            issue(
                                "EVIDENCE_SATURATION",
                                pointer="execution.research_control.unresolved_critical_gaps",
                                message="offline provisional mode in final validation requires non-empty unresolved_critical_gaps",
                                actual=gaps,
                            )
                        )
                    else:
                        issues.append(
                            issue(
                                "OFFLINE_PROVISIONAL",
                                severity="warning",
                                pointer="execution.research_control.unresolved_critical_gaps",
                                message=f"offline provisional mode active with unresolved gaps: {control.get('offline_reason')}",
                                actual=gaps,
                            )
                        )
                elif gaps != []:
                    issues.append(
                        issue(
                            "EVIDENCE_SATURATION",
                            pointer="execution.research_control.unresolved_critical_gaps",
                            message="final requires no unresolved critical gaps",
                            actual=gaps,
                        )
                    )
            queue = control.get("next_wave_queue")
            if control.get("saturation_reached") is True and queue not in (None, []):
                issues.append(
                    issue(
                        "EVIDENCE_SATURATION",
                        pointer="execution.research_control.next_wave_queue",
                        message="saturated research cannot retain a next-wave queue",
                        actual=queue,
                    )
                )
            stop_reason = control.get("stop_reason")
            if isinstance(stop_reason, str) and stop_reason.startswith("host_limit:"):
                if control.get("saturation_reached") is not False:
                    issues.append(
                        issue(
                            "EVIDENCE_SATURATION",
                            pointer="execution.research_control.saturation_reached",
                            message="host-limit handoff must remain unsaturated",
                        )
                    )
                if not isinstance(queue, list) or not queue or not all(
                    nonempty_str(item) for item in queue
                ):
                    issues.append(
                        issue(
                            "EVIDENCE_SATURATION",
                            pointer="execution.research_control.next_wave_queue",
                            message="host-limit handoff requires a non-empty resumable queue",
                        )
                    )
                if not isinstance(gaps, list) or not gaps:
                    issues.append(
                        issue(
                            "EVIDENCE_SATURATION",
                            pointer="execution.research_control.unresolved_critical_gaps",
                            message="host-limit handoff requires explicit unresolved critical gaps",
                        )
                    )
        elif "research_control" in execution:
            issues.append(issue("TYPE", pointer="execution.research_control", message="must be object"))
        d_research = execution.get("d_research")
        artifact_paths = manifest.get("artifact_paths")
        paths = artifact_paths if isinstance(artifact_paths, dict) else {}
        receipt_declared = nonempty_str(paths.get("research_import_receipt"))
        if isinstance(d_research, dict):
            research_status = d_research.get("status")
            invoked = d_research.get("invoked")
            if mode == "final" and isinstance(research_status, str) and research_status in {"unknown", "incompatible"}:
                issues.append(
                    issue(
                        "D_RESEARCH",
                        pointer="execution.d_research.status",
                        message="final output requires a resolved compatible or unavailable status",
                        actual=research_status,
                    )
                )
            if isinstance(research_status, str) and research_status in {"unknown", "unavailable", "incompatible"} and invoked is not False:
                issues.append(
                    issue(
                        "D_RESEARCH",
                        pointer="execution.d_research.invoked",
                        message=f"status {research_status!r} requires invoked=false",
                    )
                )
            if invoked is False and (
                not isinstance(quality, str) or quality not in {"limited", "unknown"}
            ):
                issues.append(
                    issue(
                        "RESEARCH_QUALITY",
                        pointer="execution.research_quality",
                        message="research without compatible D Research is limited",
                        actual=quality,
                    )
                )
            if research_status == "unavailable" and quality != "limited":
                issues.append(
                    issue(
                        "RESEARCH_QUALITY",
                        pointer="execution.research_quality",
                        message="host-native fallback must declare limited research quality",
                        actual=quality,
                    )
                )
            if isinstance(research_status, str) and research_status in {"imported", "verified"}:
                if invoked is not True:
                    issues.append(
                        issue(
                            "D_RESEARCH",
                            pointer="execution.d_research.invoked",
                            message=f"status {research_status!r} requires invoked=true",
                        )
                    )
                for field in ("path", "ledger_ref"):
                    if not nonempty_str(d_research.get(field)):
                        issues.append(
                            issue(
                                "D_RESEARCH",
                                pointer=f"execution.d_research.{field}",
                                message=f"status {research_status!r} requires {field}",
                            )
                        )
                if not receipt_declared:
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            pointer="artifact_paths.research_import_receipt",
                            message=f"status {research_status!r} requires an import receipt",
                        )
                    )
            elif receipt_declared and not (
                is_offline_provisional and quality == "limited"
                and invoked is False and research_status == "unavailable"
                and nonempty_str(d_research.get("ledger_ref"))
                and nonempty_str(paths.get("evidence_provenance"))
            ):
                issues.append(
                    issue(
                        "D_RESEARCH",
                        pointer="artifact_paths.research_import_receipt",
                        message="import receipt requires imported or verified D Research status",
                        actual=research_status,
                    )
                )
            if research_status == "available" and not nonempty_str(d_research.get("path")):
                issues.append(
                    issue(
                        "D_RESEARCH",
                        pointer="execution.d_research.path",
                        message="available D Research status requires the discovered package path",
                    )
                )
            if isinstance(research_status, str) and research_status in {"available", "imported", "verified"} and d_research.get("package_major") != 3:
                issues.append(
                    issue(
                        "LEDGER_MAJOR",
                        pointer="execution.d_research.package_major",
                        expected=3,
                        actual=d_research.get("package_major"),
                    )
                )
        adaptive = execution.get("adaptive_scope") or {}
        if isinstance(adaptive, dict):
            if mode == "final" and adaptive.get("assessed") is not True:
                issues.append(issue("ADAPTIVE_SCOPE", pointer="execution.adaptive_scope.assessed", message="must be true"))
            unit_interval(adaptive.get("overall_complexity"), "execution.adaptive_scope.overall_complexity", issues)
            dims = adaptive.get("dimensions") or {}
            if isinstance(dims, dict):
                missing = COMPLEXITY_DIMENSIONS - set(dims)
                if missing:
                    issues.append(issue("ADAPTIVE_SCOPE", pointer="execution.adaptive_scope.dimensions", message=f"missing {sorted(missing)}"))
                for name in COMPLEXITY_DIMENSIONS & set(dims):
                    unit_interval(dims.get(name), f"execution.adaptive_scope.dimensions.{name}", issues)
            else:
                issues.append(issue("TYPE", pointer="execution.adaptive_scope.dimensions", message="must be object"))
        elif "adaptive_scope" in execution:
            issues.append(issue("TYPE", pointer="execution.adaptive_scope", message="must be object"))
        checkpoints = execution.get("checkpoints")
        checkpoint_audit = execution.get("checkpoint_audit")
        if mode == "final":
            if not isinstance(checkpoints, dict):
                issues.append(issue("INCOMPLETE", pointer="execution.checkpoints", message="final requires checkpoints"))
            else:
                audit_map = checkpoint_audit if isinstance(checkpoint_audit, dict) else {}
                for name in CHECKPOINT_FIELDS:
                    if checkpoints.get(name) is True:
                        continue
                    audit_entry = audit_map.get(name)
                    if (
                        isinstance(audit_entry, dict)
                        and audit_entry.get("applicable") is False
                        and audit_entry.get("status") == "not_applicable"
                        and nonempty_str(audit_entry.get("reason"))
                    ):
                        continue
                    issues.append(
                        issue(
                            "INCOMPLETE",
                            pointer=f"execution.checkpoints.{name}",
                            message="final checkpoint must be true or explicitly proven not_applicable",
                        )
                    )

    frame = manifest.get("temporal_frame") or {}
    if isinstance(frame, dict):
        frame_mode = frame.get("mode")
        if not isinstance(frame_mode, str) or frame_mode not in TIMELINE_MODES:
            issues.append(issue("TIMELINE_MODE", pointer="temporal_frame.mode", message="invalid mode", actual=frame.get("mode")))
        for name in ("observation_cutoff", "simulation_start", "simulation_end"):
            if parse_time(frame.get(name)) is None:
                issues.append(issue("TEMPORAL_FRAME", pointer=f"temporal_frame.{name}", message="must be valid ISO date/time"))
        cutoff = parse_time(frame.get("observation_cutoff"))
        start = parse_time(frame.get("simulation_start"))
        end = parse_time(frame.get("simulation_end"))
        if start and end and start > end:
            issues.append(issue("TEMPORAL_FRAME", pointer="temporal_frame", message="simulation_start must not exceed simulation_end"))
        if cutoff and start and frame.get("mode") == "prospective_intervention" and start < cutoff:
            issues.append(issue("TEMPORAL_FRAME", pointer="temporal_frame.simulation_start", message="prospective start must be at/after cutoff"))
        if not isinstance(frame.get("future_projection"), bool):
            issues.append(issue("TYPE", pointer="temporal_frame.future_projection", message="must be boolean"))
        if "timestep" in frame and frame.get("timestep") is not None:
            if parse_timestep_seconds(frame.get("timestep")) is None:
                issues.append(
                    issue(
                        "TEMPORAL_FRAME",
                        pointer="temporal_frame.timestep",
                        message="must be supported ISO duration or compact timestep (e.g. P1M, 1d)",
                        actual=frame.get("timestep"),
                    )
                )
    scope = manifest.get("scope")
    if isinstance(scope, dict):
        if parse_duration_seconds(scope.get("horizon")) is None:
            issues.append(issue("TEMPORAL_FRAME", pointer="scope.horizon", message="must be supported ISO duration"))
        for field in ("domains", "geographies"):
            value = scope.get(field)
            if not isinstance(value, list) or not value or not all(nonempty_str(item) for item in value):
                issues.append(issue("TYPE", pointer=f"scope.{field}", message="must be a non-empty string array"))
    likelihood = manifest.get("likelihood_mode")
    if likelihood is None and isinstance(version, str) and version in {"1.2.0", "1.1.0"}:
        likelihood = "calibrated_probability"
    if not isinstance(likelihood, str) or likelihood not in {"deterministic", "relative_weight", "calibrated_probability"}:
        issues.append(issue("ENUM", pointer="likelihood_mode", message="invalid likelihood mode", actual=likelihood))
    simulation_mode = manifest.get("simulation_mode")
    if simulation_mode is None and isinstance(version, str) and version in {"1.2.0", "1.1.0"}:
        simulation_mode = "qualitative"
    if not isinstance(simulation_mode, str) or simulation_mode not in {"qualitative", "deterministic", "monte_carlo"}:
        issues.append(issue("ENUM", pointer="simulation_mode", message="invalid simulation mode", actual=simulation_mode))
    if "formula_version" in manifest and manifest.get("formula_version") not in SUPPORTED_FORMULA_VERSIONS:
        issues.append(issue("ENUM", pointer="formula_version", message="unsupported formula version", actual=manifest.get("formula_version")))
    return _check("manifest", issues)


def _manifest_assumption_ids(manifest: dict[str, Any] | None) -> set[str]:
    if not isinstance(manifest, dict):
        return set()
    return {
        str(item.get("id")).strip()
        for item in ensure_list(manifest.get("assumptions"))
        if isinstance(item, dict)
        and nonempty_str(item.get("id"))
        and str(item.get("id")).strip().startswith("assumption:")
    }


def _assess_assumption_only_workspace(
    manifest: dict[str, Any],
    nodes: list[Any],
    edges: list[Any],
    actors: list[Any],
    branches_raw: Any,
    ev_rows: list[dict[str, str]],
) -> tuple[bool, list[str]]:
    """Return (proven, failure_reasons) for a workspace-wide offline assumption-only path."""
    reasons: list[str] = []
    if ev_rows:
        return False, ["evidence_map_non_empty"]
    execution = _mapping(manifest.get("execution"))
    rc = _mapping(execution.get("research_control"))
    if rc.get("offline_provisional") is not True:
        reasons.append("offline_provisional_required")
    if execution.get("research_quality") == "best-available":
        reasons.append("best_available_cannot_be_assumption_only")
    assumption_ids = _manifest_assumption_ids(manifest)
    if not assumption_ids:
        reasons.append("manifest_assumptions_required")
    if not nodes or not edges:
        reasons.append("nodes_and_edges_required")
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            reasons.append(f"node_{idx}_invalid")
            continue
        if node.get("status") == "fact":
            reasons.append(f"node_{node.get('id', idx)}_is_fact")
        refs = [str(x) for x in ensure_list(node.get("evidence_ids")) if nonempty_str(x)]
        if refs:
            reasons.append(f"node_{node.get('id', idx)}_has_unresolved_evidence_ids")
        aref = node.get("assumption_ref")
        if not nonempty_str(aref) or str(aref) not in assumption_ids:
            reasons.append(f"node_{node.get('id', idx)}_missing_valid_assumption_ref")
    for idx, edge in enumerate(edges):
        if not isinstance(edge, dict):
            reasons.append(f"edge_{idx}_invalid")
            continue
        refs = [str(x) for x in ensure_list(edge.get("evidence")) if nonempty_str(x)]
        if refs:
            reasons.append(f"edge_{edge.get('id', idx)}_has_unresolved_evidence")
        aref = edge.get("assumption_ref")
        if not nonempty_str(aref) or str(aref) not in assumption_ids:
            reasons.append(f"edge_{edge.get('id', idx)}_missing_valid_assumption_ref")
    for idx, actor in enumerate(actors):
        if not isinstance(actor, dict):
            reasons.append(f"actor_{idx}_invalid")
            continue
        basis = actor.get("actor_basis")
        refs = [str(x) for x in ensure_list(actor.get("evidence_ids")) if nonempty_str(x)]
        if basis != "assumption" or refs:
            reasons.append(f"actor_{actor.get('id', idx)}_not_assumption_only")
    branches = branches_raw.get("branches", []) if isinstance(branches_raw, dict) else []
    for idx, branch in enumerate(branches):
        if not isinstance(branch, dict):
            reasons.append(f"branch_{idx}_invalid")
            continue
        refs = [str(x) for x in ensure_list(branch.get("evidence_ids")) if nonempty_str(x)]
        if refs:
            reasons.append(f"branch_{branch.get('id', idx)}_has_unresolved_evidence_ids")
    return (len(reasons) == 0), reasons


def evaluate_checkpoint_table(
    workspace: Path,
    manifest: dict[str, Any],
    *,
    checks: dict[str, dict[str, Any]] | None = None,
    ev_rows: list[dict[str, str]] | None = None,
    nodes: list[Any] | None = None,
    edges: list[Any] | None = None,
    actors: list[Any] | None = None,
    branches_raw: Any = None,
    human_rows: list[Any] | None = None,
    assumption_only_proven: bool = False,
    require_report: bool = True,
) -> dict[str, dict[str, Any]]:
    """Build deterministic artifact/validation checkpoint evidence table with applicability reasons."""
    checks_map = checks or {}
    execution = _mapping(manifest.get("execution"))
    adaptive = _mapping(execution.get("adaptive_scope"))
    artifact_paths = _mapping(manifest.get("artifact_paths"))

    def _rel(key: str, default: str) -> str:
        val = artifact_paths.get(key)
        return str(val) if isinstance(val, str) and val.strip() else default

    def _check_ok(key: str) -> bool:
        entry = checks_map.get(key)
        return isinstance(entry, dict) and entry.get("status") == "pass"

    def _file_exists(rel_path: str) -> bool:
        cand, path_issues = resolve_in_workspace(workspace, rel_path, must_exist=False, require_file=True)
        return not path_issues and cand is not None and cand.is_file()

    ev_list = ev_rows if ev_rows is not None else []
    node_list = nodes if nodes is not None else []
    edge_list = edges if edges is not None else []
    actor_list = actors if actors is not None else []
    human_list = human_rows if human_rows is not None else []
    branch_list = branches_raw.get("branches", []) if isinstance(branches_raw, dict) else []

    sim_mode = manifest.get("simulation_mode", "qualitative")
    trace_rel = _rel("execution_trace", "") or _rel("propagation_trace", "propagation-trace.jsonl")
    manifest_ok = _file_exists("simulation-manifest.json") and _check_ok("paths")

    # 1. initialized
    init_ok = manifest_ok and _file_exists(_rel("nodes", "nodes.json")) and _file_exists(_rel("edges", "edges.json"))
    table: dict[str, dict[str, Any]] = {
        "initialized": {
            "applicable": True,
            "status": "verified" if init_ok else "incomplete",
            "reason": "workspace manifest and core graph artifacts present" if init_ok else "missing initialized workspace artifacts",
            "artifacts": ["simulation-manifest.json", _rel("nodes", "nodes.json"), _rel("edges", "edges.json")],
        }
    }

    # 2. scope_assessed
    dims = adaptive.get("dimensions")
    dims_ok = isinstance(dims, dict) and COMPLEXITY_DIMENSIONS <= set(dims)
    scope_ok = adaptive.get("assessed") is True and dims_ok
    table["scope_assessed"] = {
        "applicable": True,
        "status": "verified" if scope_ok else "incomplete",
        "reason": "adaptive_scope assessed with complete dimensions" if scope_ok else "adaptive_scope.assessed must be true with complete complexity dimensions",
        "artifacts": ["simulation-manifest.json"],
    }

    # 3. baseline_researched
    if assumption_only_proven:
        table["baseline_researched"] = {
            "applicable": False,
            "status": "not_applicable",
            "reason": "offline_provisional_assumption_only_workspace",
            "artifacts": [_rel("evidence_map", "evidence-map.csv")],
        }
    else:
        ev_ok = _file_exists(_rel("evidence_map", "evidence-map.csv")) and len(ev_list) >= 1 and _check_ok("evidence")
        table["baseline_researched"] = {
            "applicable": True,
            "status": "verified" if ev_ok else "incomplete",
            "reason": f"evidence-map verified ({len(ev_list)} rows)" if ev_ok else "valid evidence-map rows required for baseline_researched",
            "artifacts": [_rel("evidence_map", "evidence-map.csv")],
        }

    # 4. human_tracks_completed
    if len(actor_list) == 0:
        table["human_tracks_completed"] = {
            "applicable": False,
            "status": "not_applicable",
            "reason": "no_actors_declared",
            "artifacts": [_rel("actors", "actors.json")],
        }
    else:
        material_actors = [a for a in actor_list if isinstance(a, dict) and a.get("materiality") == "material"]
        tracks_ok = (
            _check_ok("actors")
            and _check_ok("actor_protocol")
            and (not material_actors or len(human_list) >= 1)
        )
        table["human_tracks_completed"] = {
            "applicable": True,
            "status": "verified" if tracks_ok else "incomplete",
            "reason": f"actor dossiers and track protocol verified ({len(actor_list)} actors)" if tracks_ok else "actor dossiers or human-track-ledger incomplete",
            "artifacts": [_rel("actors", "actors.json"), _rel("human_track_ledger", "human-track-ledger.jsonl")],
        }

    # 5. graph_built
    graph_ok = len(node_list) >= 1 and len(edge_list) >= 1 and _check_ok("nodes") and _check_ok("edges")
    table["graph_built"] = {
        "applicable": True,
        "status": "verified" if graph_ok else "incomplete",
        "reason": f"validated causal graph ({len(node_list)} nodes, {len(edge_list)} edges)" if graph_ok else "nodes or edges missing or failed validation",
        "artifacts": [_rel("nodes", "nodes.json"), _rel("edges", "edges.json")],
    }

    # 6. propagated
    num_ok = True if sim_mode == "qualitative" else _check_ok("numerical_artifacts")
    prop_ok = _file_exists(trace_rel) and _check_ok("trace") and num_ok
    prop_artifacts = [trace_rel]
    if sim_mode in {"deterministic", "monte_carlo"}:
        prop_artifacts.extend(
            [
                _rel("computational_model", "simulation-model.json"),
                _rel("run_ledger", "simulation-run.json"),
                _rel("replay_report", "replay-report.json"),
            ]
        )
    table["propagated"] = {
        "applicable": True,
        "status": "verified" if prop_ok else "incomplete",
        "reason": "trace and numerical replay verified" if prop_ok else "trace or numerical model/run/replay artifacts incomplete",
        "artifacts": prop_artifacts,
    }

    # 7. branched
    branch_ok = _file_exists(_rel("branch_ledger", "branch-ledger.json")) and len(branch_list) >= 1 and _check_ok("branches")
    table["branched"] = {
        "applicable": True,
        "status": "verified" if branch_ok else "incomplete",
        "reason": f"branch ledger verified ({len(branch_list)} branches)" if branch_ok else "branch-ledger missing or failed validation",
        "artifacts": [_rel("branch_ledger", "branch-ledger.json")],
    }

    # 8. validated
    core_checks = [
        "resources",
        "paths",
        "evidence",
        "nodes",
        "edges",
        "actors",
        "branches",
        "trace",
        "numerical_artifacts",
        "actor_protocol",
        "temporal",
    ]
    if "interventions" in checks_map:
        core_checks.append("interventions")
    if require_report and "report" in checks_map:
        core_checks.append("report")
    # Also ensure no non-checkpoint errors in manifest check
    man_entry = _mapping(checks_map.get("manifest"))
    man_non_cp_errors = [
        item
        for item in (man_entry.get("issues") or [])
        if isinstance(item, dict)
        and item.get("severity") == "error"
        and not str(item.get("pointer") or "").startswith("execution.checkpoints")
    ]
    all_applicable_ok = all(
        entry["status"] == "verified"
        for name, entry in table.items()
        if entry["applicable"]
    )
    validated_ok = all(_check_ok(k) for k in core_checks) and not man_non_cp_errors and all_applicable_ok
    table["validated"] = {
        "applicable": True,
        "status": "verified" if validated_ok else "incomplete",
        "reason": "all applicable workspace checks passed" if validated_ok else "one or more required workspace checks failed",
        "artifacts": ["simulation-manifest.json", _rel("final_report", "REPORT.md")] if require_report else ["simulation-manifest.json"],
    }
    return table


def validate_evidence(
    rows: list[dict[str, str]],
    manifest: dict[str, Any],
    mode: str,
    *,
    assumption_only_proven: bool = False,
) -> tuple[CheckResult, set[str]]:
    issues: list[Issue] = []
    ids: set[str] = set()
    execution = manifest.get("execution")
    rc = _mapping(execution.get("research_control")) if isinstance(execution, dict) else {}
    if not rows:
        if assumption_only_proven:
            return _check(
                "evidence",
                issues,
                {
                    "evidence_rows": 0,
                    "direct_sources": 0,
                    "high_quality_direct_sources": 0,
                    "direct_source_ratio": 0.0,
                    "assumption_only": True,
                },
            ), ids
        if rc.get("offline_provisional") is True:
            issues.append(
                issue(
                    "ASSUMPTION_PROVENANCE",
                    artifact="evidence_map",
                    message="empty evidence_map requires a proven workspace-wide assumption-only path (valid assumption_ref on all nodes/edges, no fact nodes, no unresolved evidence IDs)",
                )
            )
        else:
            issues.append(issue("MISSING_FIELD", artifact="evidence_map", message="must contain at least one row"))
        return _check("evidence", issues, {"evidence_rows": 0}), ids
    required = {
        "evidence_id", "claim", "source", "source_type", "source_tier", "date", "retrieved_at",
        "access_method", "retrieval_status", "quote_or_value", "confidence", "contradiction_status",
    }
    missing_cols = required - set(rows[0])
    if missing_cols:
        issues.append(issue("MISSING_FIELD", artifact="evidence_map", message=f"missing columns {sorted(missing_cols)}"))
    unknown_cols = set(rows[0]) - EVIDENCE_COLUMNS
    for col in sorted(unknown_cols):
        issues.append(
            issue("UNKNOWN_FIELD", artifact="evidence_map", pointer=f"/evidence_map/{col}", message="unknown column refused", actual=col)
        )
    direct = 0
    high_q = 0
    quality = execution.get("research_quality", "unknown") if isinstance(execution, dict) else "unknown"
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            issues.append(issue("TYPE", pointer=f"/evidence/{idx}", message="must be object"))
            continue
        for col in sorted(set(row) - EVIDENCE_COLUMNS):
            issues.append(issue("UNKNOWN_FIELD", pointer=f"/evidence/{idx}/{col}", message="unknown column refused", actual=col))
        eid = (row.get("evidence_id") or "").strip()
        p = f"/evidence/{idx}"
        if not eid:
            issues.append(issue("EMPTY_ID", pointer=f"{p}/evidence_id", message="empty"))
        elif eid == "evidence:offline-baseline":
            issues.append(
                issue(
                    "ASSUMPTION_PROVENANCE",
                    pointer=f"{p}/evidence_id",
                    message="fabricated evidence:offline-baseline sentinel is forbidden; use assumption_ref with evidence_ids=[] on assumption-only offline workspaces",
                    actual=eid,
                )
            )
        elif eid in ids:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/evidence_id", actual=eid))
        else:
            ids.add(eid)
            if not has_id_prefix(eid, "evidence"):
                issues.append(issue("SCHEMA", pointer=f"{p}/evidence_id", message="must use evidence: prefix", actual=eid))
        for required_field in required - {"evidence_id"}:
            if not nonempty_str(row.get(required_field)):
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/{required_field}", message="required non-empty CSV value"))
        tier = row.get("source_tier", "")
        retrieval = row.get("retrieval_status", "")
        if tier and (not isinstance(tier, str) or tier not in SOURCE_TIERS):
            issues.append(issue("ENUM", pointer=f"{p}/source_tier", actual=tier))
        if retrieval and (not isinstance(retrieval, str) or retrieval not in RETRIEVAL_STATUSES):
            issues.append(issue("ENUM", pointer=f"{p}/retrieval_status", actual=retrieval))
        conf_raw = row.get("confidence", "")
        # CSV is stringly — parse carefully without silent inventing
        try:
            conf = float(conf_raw)
            if not math.isfinite(conf):
                issues.append(issue("NON_FINITE", pointer=f"{p}/confidence", actual=conf_raw))
            elif not 0.0 <= conf <= 1.0:
                issues.append(issue("RANGE", pointer=f"{p}/confidence", message="must be within [0, 1]", actual=conf))
            elif retrieval == "search-snippet" and conf > 0.45:
                issues.append(issue("SNIPPET_CONFIDENCE", pointer=f"{p}/confidence", message="cap 0.45", actual=conf))
        except (TypeError, ValueError):
            issues.append(issue("TYPE", pointer=f"{p}/confidence", message="must be numeric string", actual=conf_raw))
        if isinstance(retrieval, str) and retrieval in {"opened", "downloaded", "api", "local-file", "user-provided"}:
            direct += 1
            if isinstance(tier, str) and tier in {"primary", "authoritative-secondary"}:
                high_q += 1
    metrics = {
        "evidence_rows": len(rows),
        "direct_sources": direct,
        "high_quality_direct_sources": high_q,
        "direct_source_ratio": round(direct / len(rows), 4) if rows else 0.0,
    }
    if quality == "best-available" and high_q < 1:
        issues.append(issue("SOURCE_QUALITY", artifact="evidence_map", message="needs high-quality direct sources"))
    return _check("evidence", issues, metrics), ids


def _validate_node_details(raw: dict[str, Any], p: str, issues: list[Issue]) -> None:
    """Schema 2.1 optional ``details``: discriminated by the node ``type``."""
    details = raw.get("details")
    if details is None:
        return
    if not isinstance(details, dict):
        issues.append(issue("TYPE", pointer=f"{p}/details", message="must be object"))
        return
    node_type = raw.get("type")
    allowed = NODE_DETAILS_FIELDS.get(str(node_type))
    if allowed is None:
        # Invalid node type is reported by the type check itself.
        return
    reject_unknown_fields(details, allowed, f"{p}/details", issues)


def _validate_node_extensions(raw: dict[str, Any], p: str, issues: list[Issue]) -> None:
    """Schema 2.1 optional ``extensions``: namespaced keys, free-form values."""
    extensions = raw.get("extensions")
    if extensions is None:
        return
    if not isinstance(extensions, dict):
        issues.append(issue("TYPE", pointer=f"{p}/extensions", message="must be object"))
        return
    for key in sorted(extensions):
        if not isinstance(key, str) or not EXTENSION_KEY_RE.fullmatch(key):
            issues.append(
                issue(
                    "SCHEMA",
                    pointer=f"{p}/extensions/{key}",
                    message="extension keys must be namespaced (e.g. org.example/field)",
                    actual=key,
                )
            )


def _timestep_to_days(candidate: Any) -> float | None:
    if is_number(candidate) and float(candidate) > 0:
        return float(candidate)
    sec = parse_timestep_seconds(candidate)
    if sec is not None and sec > 0:
        return sec / 86400.0
    return None


def _manifest_timestep_days(manifest: dict[str, Any]) -> float:
    eng = _mapping(manifest.get("engine_config"))
    tf = _mapping(manifest.get("temporal_frame"))
    for candidate in (eng.get("timestep"), tf.get("timestep")):
        days = _timestep_to_days(candidate)
        if days is not None:
            return days
    return 1.0


def _resolve_workspace_timestep_days(workspace: Path, manifest: dict[str, Any]) -> float:
    raw_paths = _mapping(manifest.get("artifact_paths"))
    cfg_rel = str(raw_paths.get("simulation_config") or "simulation-config.json")
    cfg_path, cfg_iss = resolve_in_workspace(workspace, cfg_rel, must_exist=False, require_file=True)
    if not cfg_iss and cfg_path is not None and cfg_path.is_file():
        cfg_data, cfg_load_iss = load_json_secure(cfg_path)
        if not cfg_load_iss and isinstance(cfg_data, dict):
            days = _timestep_to_days(cfg_data.get("timestep"))
            if days is not None:
                return days
    return _manifest_timestep_days(manifest)


def validate_nodes(
    nodes: list[Any],
    evidence_ids: set[str],
    manifest: dict[str, Any],
    *,
    timestep_days: float | None = None,
) -> tuple[CheckResult, set[str]]:
    issues: list[Issue] = []
    ids: set[str] = set()
    cutoff = parse_time(_mapping(manifest.get("temporal_frame")).get("observation_cutoff"))
    schema_2_1 = manifest.get("schema_version") == SCHEMA_VERSION_2_1
    node_allowed_fields = NODE_FIELDS | NODE_V2_1_EXTRA_FIELDS if schema_2_1 else NODE_FIELDS
    effective_timestep_days = float(timestep_days) if timestep_days is not None else _manifest_timestep_days(manifest)
    for idx, raw in enumerate(nodes):
        p = f"/nodes/{idx}"
        if not isinstance(raw, dict):
            issues.append(issue("TYPE", pointer=p, message="must be object"))
            continue
        reject_unknown_fields(raw, node_allowed_fields, p, issues)
        if schema_2_1:
            _validate_node_details(raw, p, issues)
            _validate_node_extensions(raw, p, issues)
        for required in (
            "id",
            "type",
            "name",
            "description",
            "time",
            "state_before",
            "trigger",
            "mechanism",
            "state_after",
            "lag",
            "evidence_ids",
            "status",
            "timeline",
            "confidence",
        ):
            if required not in raw:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/{required}", message="required"))
        nid = raw.get("id")
        if not nonempty_str(nid):
            issues.append(issue("EMPTY_ID", pointer=f"{p}/id", message="empty"))
        elif nid in ids:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/id", actual=nid))
        else:
            ids.add(str(nid))
            if not has_id_prefix(nid, "node"):
                issues.append(issue("SCHEMA", pointer=f"{p}/id", message="invalid node ID prefix", actual=nid))
        node_type = raw.get("type")
        if not isinstance(node_type, str) or node_type not in NODE_TYPES:
            issues.append(issue("ENUM", pointer=f"{p}/type", actual=raw.get("type")))
        status = raw.get("status")
        if not isinstance(status, str) or (
            status not in LEGACY_STATUS and status not in EPISTEMIC_STATUS
        ):
            issues.append(issue("ENUM", pointer=f"{p}/status", actual=status))
        timeline = raw.get("timeline")
        if timeline is not None and (
            not isinstance(timeline, str) or timeline not in TIMELINE_LABELS
        ):
            issues.append(issue("ENUM", pointer=f"{p}/timeline", actual=raw.get("timeline")))
        assumption_ids = _manifest_assumption_ids(manifest)
        refs = [str(x) for x in ensure_list(raw.get("evidence_ids")) if nonempty_str(x)]
        for r in refs:
            if r not in evidence_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/evidence_ids", actual=r))
        if status == "fact" and not refs:
            issues.append(issue("FACT_PROVENANCE", pointer=f"{p}/evidence_ids", message="fact requires evidence"))
        node_aref = raw.get("assumption_ref")
        if status == "assumption" and not nonempty_str(node_aref):
            issues.append(issue("ASSUMPTION", pointer=p, message="assumption requires assumption_ref"))
        if nonempty_str(node_aref):
            aref_str = str(node_aref).strip()
            if not aref_str.startswith("assumption:"):
                issues.append(
                    issue(
                        "ASSUMPTION_PROVENANCE",
                        pointer=f"{p}/assumption_ref",
                        message="assumption_ref must start with assumption:",
                        actual=node_aref,
                    )
                )
            elif "assumptions" in manifest and aref_str not in assumption_ids:
                issues.append(
                    issue(
                        "ASSUMPTION_PROVENANCE",
                        pointer=f"{p}/assumption_ref",
                        message="assumption_ref does not match any manifest assumption record",
                        actual=node_aref,
                    )
                )
        if not refs and not nonempty_str(node_aref) and not evidence_ids and status != "fact":
            issues.append(
                issue(
                    "ASSUMPTION_PROVENANCE",
                    pointer=p,
                    message="node with empty evidence_ids on assumption-only workspace requires valid assumption_ref",
                )
            )
        if status == "fact" and not refs and nonempty_str(node_aref):
            issues.append(issue("ASSUMPTION", pointer=p, message="assumption must not pretend to be evidence-backed fact"))
        nt = parse_time(raw.get("time"))
        if nt is None:
            issues.append(issue("TEMPORAL_FRAME", pointer=f"{p}/time", message="must be valid ISO date/time"))
        if nt and cutoff and nt > cutoff and status == "fact":
            issues.append(issue("FUTURE_FACT", pointer=f"{p}/status", message="post-cutoff cannot be fact"))
        if not nonempty_str(raw.get("mechanism")) or len(str(raw.get("mechanism", "")).split()) < 10:
            issues.append(issue("MECHANISM", pointer=f"{p}/mechanism", message="need concrete mechanism"))
        unit_interval(raw.get("confidence"), f"{p}/confidence", issues)
        if "probability" in raw and raw.get("probability") is not None:
            unit_interval(raw.get("probability"), f"{p}/probability", issues)
            if manifest.get("likelihood_mode") != "calibrated_probability":
                issues.append(
                    issue(
                        "PROBABILITY_UNCALIBRATED",
                        pointer=f"{p}/probability",
                        message="node probability requires calibrated_probability mode",
                    )
                )
        if parse_duration_seconds(raw.get("lag")) is None:
            issues.append(issue("LAG", pointer=f"{p}/lag", message="must be supported ISO duration", actual=raw.get("lag")))
        for field, allowed in (
            ("state_before", NODE_STATE_FIELDS),
            ("state_after", NODE_STATE_FIELDS),
            ("trigger", NODE_TRIGGER_FIELDS),
            ("sensitivity", NODE_SENSITIVITY_FIELDS),
        ):
            value = raw.get(field)
            if field == "sensitivity" and value is None:
                continue
            if not isinstance(value, dict):
                issues.append(issue("TYPE", pointer=f"{p}/{field}", message="must be object"))
            else:
                reject_unknown_fields(value, allowed, f"{p}/{field}", issues)
        for state_name in ("state_before", "state_after"):
            state = raw.get(state_name)
            if isinstance(state, dict):
                if not nonempty_str(state.get("summary")):
                    issues.append(issue("MISSING_FIELD", pointer=f"{p}/{state_name}/summary", message="required"))
                if "value" in state:
                    refuse_string_number(state.get("value"), f"{p}/{state_name}/value", issues)
        trigger = raw.get("trigger")
        if isinstance(trigger, dict):
            for field in ("kind", "description"):
                if not nonempty_str(trigger.get(field)):
                    issues.append(issue("MISSING_FIELD", pointer=f"{p}/trigger/{field}", message="required"))
            if "magnitude" in trigger:
                refuse_string_number(trigger.get("magnitude"), f"{p}/trigger/magnitude", issues)
        if "baseline" in raw:
            refuse_string_number(raw.get("baseline"), f"{p}/baseline", issues)
        init_val: float | None = None
        if "initial_value" in raw and raw.get("initial_value") is not None:
            init_val = refuse_string_number(raw.get("initial_value"), f"{p}/initial_value", issues)
        raw_bounds = raw.get("bounds")
        lo_bound: float | None = None
        hi_bound: float | None = None
        if isinstance(raw_bounds, list):
            if len(raw_bounds) != 2:
                issues.append(issue("RANGE", pointer=f"{p}/bounds", message="bounds must contain [min, max]", actual=raw_bounds))
            else:
                if raw_bounds[0] is not None:
                    lo_bound = refuse_string_number(raw_bounds[0], f"{p}/bounds/0", issues)
                if raw_bounds[1] is not None:
                    hi_bound = refuse_string_number(raw_bounds[1], f"{p}/bounds/1", issues)
                if lo_bound is not None and hi_bound is not None and lo_bound > hi_bound:
                    issues.append(issue("RANGE", pointer=f"{p}/bounds", message="lower bound exceeds upper bound", actual=raw_bounds))
        elif "bounds" in raw and raw_bounds is not None:
            issues.append(issue("TYPE", pointer=f"{p}/bounds", message="bounds must be a 2-element list"))
        if init_val is not None:
            if (lo_bound is not None and init_val < lo_bound) or (hi_bound is not None and init_val > hi_bound):
                issues.append(
                    issue(
                        "RANGE",
                        pointer=f"{p}/initial_value",
                        message="initial_value must lie within declared bounds",
                        actual=init_val,
                        expected=raw_bounds,
                    )
                )
        if "scale" in raw and raw.get("scale") not in {"level", "flow", "stock"}:
            issues.append(
                issue(
                    "ENUM",
                    pointer=f"{p}/scale",
                    message="must be level, flow, or stock",
                    actual=raw.get("scale"),
                )
            )
        if "retention" in raw and "decay_rate" in raw:
            issues.append(issue("SCHEMA", pointer=p, message="stock declares both retention and decay_rate"))
        if "retention" in raw:
            retention, support = _validate_scalar_spec(raw.get("retention"), f"{p}/retention", issues)
            if retention is not None and not 0 <= retention <= 1:
                issues.append(
                    issue(
                        "RANGE",
                        pointer=f"{p}/retention",
                        message="must be in [0,1]",
                        actual=retention,
                    )
                )
            if support is not None and not 0 <= support[0] <= support[1] <= 1:
                issues.append(issue("RANGE", pointer=f"{p}/retention", message="distribution support must stay in [0,1]"))
            if raw.get("scale") != "stock":
                issues.append(
                    issue(
                        "SCHEMA",
                        pointer=f"{p}/retention",
                        message="retention is only valid for stock variables",
                    )
                )
        if "decay_rate" in raw:
            decay_rate, support = _validate_scalar_spec(raw.get("decay_rate"), f"{p}/decay_rate", issues)
            if decay_rate is not None and decay_rate < 0:
                issues.append(issue("RANGE", pointer=f"{p}/decay_rate", message="must be non-negative"))
            if support is not None and support[0] < 0:
                issues.append(issue("RANGE", pointer=f"{p}/decay_rate", message="distribution support must be non-negative"))
            if raw.get("scale") != "stock":
                issues.append(issue("SCHEMA", pointer=f"{p}/decay_rate", message="decay_rate is only valid for stock variables"))
        if "retention_unit" in raw:
            retention_unit = raw.get("retention_unit")
            if not isinstance(retention_unit, str) or retention_unit not in RETENTION_UNITS:
                issues.append(
                    issue(
                        "ENUM",
                        pointer=f"{p}/retention_unit",
                        message="must be per_tick or per_day",
                        actual=retention_unit,
                    )
                )
            if raw.get("scale") != "stock":
                issues.append(
                    issue(
                        "SCHEMA",
                        pointer=f"{p}/retention_unit",
                        message="retention_unit is only valid for stock variables",
                    )
                )
        if "retention_mode" in raw:
            retention_mode = raw.get("retention_mode")
            if not isinstance(retention_mode, str) or retention_mode not in RETENTION_MODES:
                issues.append(
                    issue(
                        "ENUM",
                        pointer=f"{p}/retention_mode",
                        message="must be baseline or zero",
                        actual=retention_mode,
                    )
                )
            if raw.get("scale") != "stock":
                issues.append(
                    issue(
                        "SCHEMA",
                        pointer=f"{p}/retention_mode",
                        message="retention_mode is only valid for stock variables",
                    )
                )
        if "inertia" in raw:
            inertia_val = refuse_string_number(raw.get("inertia"), f"{p}/inertia", issues)
            if inertia_val is not None and not 0.0 <= inertia_val < 1.0:
                issues.append(
                    issue(
                        "RANGE",
                        pointer=f"{p}/inertia",
                        message="must be in [0, 1)",
                        actual=inertia_val,
                    )
                )
        has_retention_param = any(
            key in raw
            for key in ("retention", "retention_distribution", "decay_rate", "decay_rate_distribution")
        )
        if raw.get("scale") == "stock" and has_retention_param and "retention_unit" not in raw and effective_timestep_days >= 7.0:
            rep_ret: float | None = None
            raw_ret = raw.get("retention")
            raw_dec = raw.get("decay_rate")
            if isinstance(raw_ret, (int, float)) and not isinstance(raw_ret, bool):
                rep_ret = float(raw_ret)
            elif isinstance(raw_ret, dict):
                for key in ("value", "mean", "mode"):
                    val = raw_ret.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        rep_ret = float(val)
                        break
            elif isinstance(raw_dec, (int, float)) and not isinstance(raw_dec, bool) and float(raw_dec) >= 0:
                rep_ret = math.exp(-float(raw_dec))
            elif isinstance(raw_dec, dict):
                for key in ("value", "mean", "mode"):
                    val = raw_dec.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) >= 0:
                        rep_ret = math.exp(-float(val))
                        break
            collapse_note = ""
            if rep_ret is not None and 0.0 < rep_ret < 0.98:
                per_tick = rep_ret ** effective_timestep_days
                collapse_note = f" (retention={rep_ret:.4g} collapses to {per_tick:.4g} per tick over {effective_timestep_days:.4g} days)"
            issues.append(
                issue(
                    "STOCK_RETENTION_UNIT_IMPLICIT",
                    severity="warning",
                    pointer=f"{p}/retention_unit",
                    message=(
                        f"stock node {raw.get('id')} specifies retention/decay without retention_unit under "
                        f"timestep={effective_timestep_days:.4g}d (>=7d){collapse_note}; default 'per_day' "
                        f"applies retention**dt decay and multiplies rate inflows by dt. Explicitly set "
                        f"\"retention_unit\": \"per_tick\" or \"per_day\"."
                    ),
                )
            )
    return _check("nodes", issues, {"nodes": len(ids)}), ids


def validate_edges(
    edges: list[Any],
    node_ids: set[str],
    evidence_ids: set[str],
    node_types: dict[str, Any] | None = None,
    node_scales: dict[str, Any] | None = None,
    nodes_by_id: dict[str, dict[str, Any]] | None = None,
    manifest: dict[str, Any] | None = None,
    mode: str = "draft",
) -> tuple[CheckResult, dict[str, dict[str, Any]]]:
    issues: list[Issue] = []
    by_id: dict[str, dict[str, Any]] = {}
    assumption_ids = _manifest_assumption_ids(manifest)
    ws_timestep_raw = _mapping(_mapping(manifest).get("temporal_frame")).get("timestep")
    ws_timestep = str(ws_timestep_raw).strip() if isinstance(ws_timestep_raw, str) and ws_timestep_raw.strip() else None
    for idx, raw in enumerate(edges):
        p = f"/edges/{idx}"
        if not isinstance(raw, dict):
            issues.append(issue("TYPE", pointer=p, message="must be object"))
            continue
        reject_unknown_fields(raw, EDGE_FIELDS, p, issues)
        if "lag_ticks" in raw and (type(raw["lag_ticks"]) is not int or raw["lag_ticks"] < 0):
            issues.append(issue("TYPE", pointer=f"{p}/lag_ticks", message="must be a non-negative integer"))
        if "lag_unit" in raw and raw["lag_unit"] not in {"ticks", "days", "weeks", "months", "quarters", "years"}:
            issues.append(issue("LAG", pointer=f"{p}/lag_unit", message="unsupported lag unit", actual=raw["lag_unit"]))
        if "lag_duration" in raw and raw["lag_duration"] is not None:
            if not isinstance(raw["lag_duration"], str) or parse_duration_seconds(raw["lag_duration"]) is None:
                issues.append(issue("LAG", pointer=f"{p}/lag_duration", message="unsupported ISO lag duration", actual=raw["lag_duration"]))
        if "lag_conversion_policy" in raw and raw["lag_conversion_policy"] is not None and not isinstance(raw["lag_conversion_policy"], str):
            issues.append(issue("TYPE", pointer=f"{p}/lag_conversion_policy", message="must be string", actual=raw["lag_conversion_policy"]))
        for lag_v in check_annotated_edge_lag_consistency(raw, timestep=ws_timestep, pointer_prefix=p):
            if lag_v["pointer"] == f"{p}/lag_unit" and raw.get("lag_unit") not in {"ticks", "days", "weeks", "months", "quarters", "years"}:
                continue
            if lag_v["pointer"] == f"{p}/lag_duration" and raw.get("lag_duration") is not None and (not isinstance(raw.get("lag_duration"), str) or parse_duration_seconds(raw.get("lag_duration")) is None):
                continue
            issues.append(
                issue(
                    "LAG",
                    pointer=lag_v["pointer"],
                    message=lag_v["message"],
                    expected=lag_v.get("expected"),
                    actual=lag_v.get("actual"),
                )
            )
        for required in (
            "id",
            "from",
            "to",
            "relation",
            "sign",
            "base_strength",
            "evidence_confidence",
            "mechanism",
            "lag_distribution",
            "context_modifiers",
            "status",
            "transform",
            "effect_parameter",
        ):
            if required not in raw:
                if required == "evidence_confidence" and "confidence" in raw:
                    # Accepted alias: a lone ``confidence`` normalizes to the
                    # canonical ``evidence_confidence`` field.
                    continue
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/{required}", message="required"))
        eid = raw.get("id")
        if not nonempty_str(eid):
            issues.append(issue("EMPTY_ID", pointer=f"{p}/id", message="empty"))
        elif eid in by_id:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/id", actual=eid))
        else:
            normalized = dict(raw)
            if "evidence_confidence" not in normalized and "confidence" in normalized:
                normalized["evidence_confidence"] = normalized["confidence"]
            by_id[str(eid)] = normalized
            if not has_id_prefix(eid, "edge"):
                issues.append(issue("SCHEMA", pointer=f"{p}/id", message="invalid edge ID prefix", actual=eid))
        for ep in ("from", "to"):
            if raw.get(ep) not in node_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/{ep}", actual=raw.get(ep)))
        rel = raw.get("relation")
        if not isinstance(rel, str) or rel not in RELATION_ALLOWED:
            issues.append(issue("RELATION", pointer=f"{p}/relation", message="invalid relation", actual=rel))
        sign = raw.get("sign")
        if sign not in (-1, 1):
            issues.append(issue("SIGN", pointer=f"{p}/sign", message="must be -1 or 1", actual=sign))
        # relation/sign consistency
        if isinstance(rel, str) and rel in {"decreases", "inhibits", "prevents", "dampens"} and sign == 1:
            issues.append(issue("SIGN", pointer=f"{p}/sign", message="relation implies negative sign"))
        if isinstance(rel, str) and rel in {"increases", "enables", "causes", "amplifies", "triggers"} and sign == -1:
            issues.append(issue("SIGN", pointer=f"{p}/sign", message="relation implies positive sign"))
        refuse_string_number(raw.get("base_strength"), f"{p}/base_strength", issues)
        # ``confidence`` is an accepted alias for ``evidence_confidence``:
        # alone it normalizes to the canonical field; when both are present and
        # equal the canonical field wins silently; when they diverge the
        # canonical field still wins, with a non-fatal warning.
        if "confidence" in raw:
            unit_interval(raw.get("confidence"), f"{p}/confidence", issues)
        if "evidence_confidence" in raw:
            unit_interval(raw.get("evidence_confidence"), f"{p}/evidence_confidence", issues)
        if "confidence" in raw and "evidence_confidence" in raw:
            alias = raw.get("confidence")
            canonical = raw.get("evidence_confidence")
            if (
                isinstance(alias, (int, float))
                and isinstance(canonical, (int, float))
                and not isinstance(alias, bool)
                and not isinstance(canonical, bool)
                and float(alias) != float(canonical)
            ):
                issues.append(
                    issue(
                        "CONFIDENCE_ALIAS",
                        severity="warning",
                        pointer=f"{p}/confidence",
                        message="confidence diverges from evidence_confidence; canonical evidence_confidence wins",
                        expected=canonical,
                        actual=alias,
                    )
                )
        if "existence_prob" in raw:
            unit_interval(raw.get("existence_prob"), f"{p}/existence_prob", issues)
        edge_status = raw.get("status")
        if not isinstance(edge_status, str) or edge_status not in EDGE_STATUS:
            issues.append(issue("ENUM", pointer=f"{p}/status", message="invalid edge status", actual=raw.get("status")))
        transform = raw.get("transform")
        if not isinstance(transform, str) or transform not in TRANSFORMS:
            issues.append(issue("SCHEMA", pointer=f"{p}/transform", message="unsupported transform", actual=raw.get("transform")))
        parameters = raw.get("transform_parameters")
        if parameters is not None:
            if not isinstance(parameters, dict):
                issues.append(issue("TYPE", pointer=f"{p}/transform_parameters", message="must be object"))
            else:
                reject_unknown_fields(
                    parameters,
                    TRANSFORM_PARAMETER_FIELDS,
                    f"{p}/transform_parameters",
                    issues,
                )
                allowed_by_transform = {
                    "linear": set(),
                    "elasticity": set(),
                    "identity": set(),
                    "logistic": {"midpoint", "steepness"},
                    "threshold": {"mode", "threshold", "deadband", "theta_on", "theta_off"},
                }
                unsupported = set(parameters) - allowed_by_transform.get(str(transform), set())
                if unsupported:
                    issues.append(issue("SCHEMA", pointer=f"{p}/transform_parameters", message=f"unsupported parameters: {', '.join(sorted(unsupported))}"))
                parsed_parameters: dict[str, float] = {}
                for field, value in parameters.items():
                    if field == "mode":
                        if value not in {"above", "below", "deadband", "hysteresis"}:
                            issues.append(issue("ENUM", pointer=f"{p}/transform_parameters/mode", actual=value))
                        continue
                    parsed_parameter, support = _validate_scalar_spec(
                        value, f"{p}/transform_parameters/{field}", issues
                    )
                    if parsed_parameter is not None:
                        parsed_parameters[field] = parsed_parameter
                    if field == "steepness" and parsed_parameter is not None and parsed_parameter <= 0:
                        issues.append(
                            issue(
                                "RANGE",
                                pointer=f"{p}/transform_parameters/steepness",
                                message="must be positive",
                                actual=parsed_parameter,
                            )
                        )
                    if field in {"steepness", "deadband", "theta_on", "theta_off"} and support is not None and support[0] < 0:
                        issues.append(issue("RANGE", pointer=f"{p}/transform_parameters/{field}", message="distribution support must be non-negative"))
                threshold_mode = str(parameters.get("mode", "above"))
                if transform == "threshold" and threshold_mode == "hysteresis":
                    if not {"theta_on", "theta_off"} <= set(parsed_parameters):
                        issues.append(issue("MISSING_FIELD", pointer=f"{p}/transform_parameters", message="hysteresis requires theta_on and theta_off"))
                    elif not parsed_parameters["theta_on"] >= parsed_parameters["theta_off"] >= 0:
                        issues.append(issue("RANGE", pointer=f"{p}/transform_parameters", message="hysteresis requires theta_on >= theta_off >= 0"))
        if transform in {"linear", "elasticity", "identity"} and parameters not in (None, {}):
            issues.append(
                issue(
                    "SCHEMA",
                    pointer=f"{p}/transform_parameters",
                    message=f"{transform} does not accept transform parameters",
                )
            )
        if transform == "identity" and raw.get("effect_distribution") is not None:
            issues.append(issue("SCHEMA", pointer=f"{p}/effect_distribution", message="identity cannot use effect_distribution"))
        if "effect_distribution" in raw:
            _validate_scalar_spec(raw.get("effect_distribution"), f"{p}/effect_distribution", issues)
        integration = raw.get("integration")
        if integration is not None and integration not in {"rate", "impulse"}:
            issues.append(issue("ENUM", pointer=f"{p}/integration", actual=integration))
        if integration == "rate" and node_scales is not None and node_scales.get(str(raw.get("to")), "level") != "stock":
            issues.append(issue("SCHEMA", pointer=f"{p}/integration", message="rate integration requires stock target"))
        if "input_mode" in raw:
            edge_input_mode = raw.get("input_mode")
            if not isinstance(edge_input_mode, str) or edge_input_mode not in INPUT_MODES:
                issues.append(
                    issue(
                        "ENUM",
                        pointer=f"{p}/input_mode",
                        message="must be level, deviation, or log_ratio",
                        actual=edge_input_mode,
                    )
                )
            elif raw.get("transform") == "elasticity" and edge_input_mode == "deviation":
                src_node = (nodes_by_id or {}).get(str(raw.get("from")))
                src_baseline = src_node.get("baseline") if isinstance(src_node, dict) else None
                src_bounds = src_node.get("bounds") if isinstance(src_node, dict) else None
                non_unit_scale = (
                    src_node is None
                    or not is_number(src_baseline)
                    or abs(float(src_baseline)) > 1.0
                )
                if not non_unit_scale and isinstance(src_bounds, (list, tuple)) and len(src_bounds) == 2:
                    lo_b, hi_b = src_bounds[0], src_bounds[1]
                    if is_number(lo_b) and is_number(hi_b) and (float(hi_b) - float(lo_b)) > 2.0:
                        non_unit_scale = True
                if non_unit_scale or (
                    isinstance(src_node, dict)
                    and not (isinstance(src_bounds, (list, tuple)) and len(src_bounds) == 2)
                ):
                    issues.append(
                        issue(
                            "ELASTICITY_DEVIATION_SCALE_RISK",
                            severity="warning",
                            pointer=f"{p}/input_mode",
                            message=(
                                "elasticity edge explicitly sets input_mode='deviation', passing raw differences into "
                                "expm1(coeff * x_eff) which can explode on non-unit deltas; prefer input_mode='log_ratio' "
                                "(with positive source baseline)."
                            ),
                            actual="deviation",
                        )
                    )
        elif (
            isinstance(manifest, dict)
            and manifest.get("formula_version") == FORMULA_VERSION_2_2
            and raw.get("transform") == "elasticity"
            and nodes_by_id is not None
        ):
            src_node = nodes_by_id.get(str(raw.get("from")))
            if isinstance(src_node, dict):
                raw_base = src_node.get("baseline")
                base_val = float(raw_base) if is_number(raw_base) else 0.0
                if not math.isfinite(base_val) or base_val <= 0.0:
                    issues.append(
                        issue(
                            "RANGE",
                            pointer=f"{p}/from",
                            message=(
                                f"elasticity edge defaults to input_mode='log_ratio' in formula_version 2.2.0 and "
                                f"requires positive baseline on source {raw.get('from')}"
                            ),
                            actual=base_val,
                        )
                    )
        if not nonempty_str(raw.get("mechanism")) or len(str(raw.get("mechanism", "")).split()) < 10:
            issues.append(issue("MECHANISM", pointer=f"{p}/mechanism", message="mechanism required"))
        lag = raw.get("lag_distribution")
        if not isinstance(lag, dict):
            issues.append(issue("LAG", pointer=f"{p}/lag_distribution", message="requires object"))
        else:
            reject_unknown_fields(lag, LAG_FIELDS, f"{p}/lag_distribution", issues)
            ltype = lag.get("type")
            if not isinstance(ltype, str) or ltype not in LAG_TYPES:
                issues.append(issue("LAG", pointer=f"{p}/lag_distribution/type", message="invalid lag type", actual=ltype))
            required_by_type = {
                "fixed": ("fixed",),
                "uniform": ("min", "max"),
                "triangular": ("min", "mode", "max"),
                "truncated_exponential": ("min", "max", "rate"),
            }
            for field in required_by_type.get(str(ltype), ()):
                if field not in lag:
                    issues.append(issue("LAG", pointer=f"{p}/lag_distribution/{field}", message=f"{ltype} requires {field}"))
            duration_fields = [field for field in ("fixed", "min", "mode", "max", "mean") if field in lag]
            parsed: dict[str, float] = {}
            for field in duration_fields:
                seconds = parse_duration_seconds(lag.get(field))
                if seconds is None:
                    issues.append(issue("LAG", pointer=f"{p}/lag_distribution/{field}", message="must be supported ISO duration", actual=lag.get(field)))
                else:
                    parsed[field] = seconds
            if "rate" in lag:
                rate = refuse_string_number(lag.get("rate"), f"{p}/lag_distribution/rate", issues)
                if rate is not None and rate <= 0:
                    issues.append(issue("RANGE", pointer=f"{p}/lag_distribution/rate", message="must be positive", actual=rate))
            if "min" in parsed and "max" in parsed and parsed["min"] > parsed["max"]:
                issues.append(issue("LAG_ORDER", pointer=f"{p}/lag_distribution", message="min > max"))
            if "mode" in parsed and "min" in parsed and parsed["mode"] < parsed["min"]:
                issues.append(issue("LAG_ORDER", pointer=f"{p}/lag_distribution/mode", message="mode < min"))
            if "mode" in parsed and "max" in parsed and parsed["mode"] > parsed["max"]:
                issues.append(issue("LAG_ORDER", pointer=f"{p}/lag_distribution/mode", message="mode > max"))
        mods = raw.get("context_modifiers")
        # An explicit empty list is a valid declaration that no context
        # modulates this edge; only a missing or non-list value is an error.
        if not isinstance(mods, list):
            issues.append(issue("CONTEXT", pointer=f"{p}/context_modifiers", message="requires modifiers"))
        else:
            for mi, mod in enumerate(mods):
                if not isinstance(mod, dict):
                    continue
                reject_unknown_fields(mod, CONTEXT_MODIFIER_FIELDS, f"{p}/context_modifiers/{mi}", issues)
                ctx = mod.get("context")
                if ctx not in node_ids:
                    issues.append(issue("CONTEXT_MISSING", pointer=f"{p}/context_modifiers/{mi}/context", actual=ctx))
                elif node_types is not None and node_types.get(str(ctx)) != "context":
                    issues.append(issue("CONTEXT_MISSING", pointer=f"{p}/context_modifiers/{mi}/context", message="must reference context node", actual=ctx))
                m = refuse_string_number(mod.get("multiplier"), f"{p}/context_modifiers/{mi}/multiplier", issues)
                if m is not None and (m <= 0 or not math.isfinite(m)):
                    issues.append(issue("MULTIPLIER", pointer=f"{p}/context_modifiers/{mi}/multiplier", actual=m))
                if not nonempty_str(mod.get("rationale")):
                    issues.append(issue("MULTIPLIER", pointer=f"{p}/context_modifiers/{mi}/rationale", message="required"))
        if raw.get("from") == raw.get("to"):
            if (not isinstance(rel, str) or rel not in {"feedback", "autoregressive"}) and raw.get("feedback_policy") is None:
                issues.append(issue("SELF_EDGE", pointer=p, message="self-edge requires feedback/autoregressive policy"))
        ev = ensure_list(raw.get("evidence"))
        edge_aref = raw.get("assumption_ref")
        if not ev and not nonempty_str(edge_aref):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/evidence", message="evidence or assumption required"))
        if nonempty_str(edge_aref):
            aref_str = str(edge_aref).strip()
            if not aref_str.startswith("assumption:"):
                issues.append(
                    issue(
                        "ASSUMPTION_PROVENANCE",
                        pointer=f"{p}/assumption_ref",
                        message="assumption_ref must start with assumption:",
                        actual=edge_aref,
                    )
                )
            elif manifest is not None and "assumptions" in manifest and aref_str not in assumption_ids:
                issues.append(
                    issue(
                        "ASSUMPTION_PROVENANCE",
                        pointer=f"{p}/assumption_ref",
                        message="assumption_ref does not match any manifest assumption record",
                        actual=edge_aref,
                    )
                )
        for r in ev:
            if r not in evidence_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/evidence", actual=r))
        if mode == "final" and raw.get("status") != "admitted":
            issues.append(
                issue(
                    "INCOMPLETE",
                    pointer=f"{p}/status",
                    message="final simulation edges must have status 'admitted'",
                    actual=raw.get("status"),
                )
            )
        effect = raw.get("effect_parameter")
        if not isinstance(effect, dict):
            issues.append(issue("TYPE", pointer=f"{p}/effect_parameter", message="must be object"))
        else:
            reject_unknown_fields(effect, EFFECT_PARAMETER_FIELDS, f"{p}/effect_parameter", issues)
            if not nonempty_str(effect.get("kind")):
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/effect_parameter/kind", message="required"))
            numeric_present = False
            for field in ("reference_value", "lower", "upper"):
                if field in effect:
                    numeric_present = True
                    refuse_string_number(effect.get(field), f"{p}/effect_parameter/{field}", issues)
            if not numeric_present and "distribution" not in effect:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/effect_parameter", message="requires numerical reference or distribution"))
        if "gate" in raw and raw["gate"] is not None:
            _validate_gate_object(raw["gate"], f"{p}/gate", issues, node_ids=node_ids)
    return _check("edges", issues, {"edges": len(by_id)}), by_id


def validate_interventions(
    interventions: Any,
    node_ids: set[str],
    node_scales: dict[str, str],
    manifest: dict[str, Any],
    *,
    artifact_name: str = "interventions.json",
    load_issues: list[Issue] | None = None,
) -> CheckResult:
    issues: list[Issue] = list(load_issues or [])
    if interventions is None:
        if not issues:
            issues.append(issue("TYPE", artifact=artifact_name, message="top-level must be array"))
        return _check("interventions", issues, {"interventions": 0})
    if not isinstance(interventions, list):
        issues.append(issue("TYPE", artifact=artifact_name, message="top-level must be array"))
        return _check("interventions", issues, {"interventions": 0})

    execution = _mapping(manifest.get("execution"))
    formula_version = str(execution.get("formula_version") or manifest.get("formula_version") or "2.1.0")
    seen_ids: set[str] = set()

    for idx, raw in enumerate(interventions):
        p = f"/interventions/{idx}"
        if not isinstance(raw, dict):
            issues.append(issue("TYPE", artifact=artifact_name, pointer=p, message="intervention must be object"))
            continue
        reject_unknown_fields(raw, INTERVENTION_FIELDS, p, issues)

        iv_id = raw.get("id")
        if not nonempty_str(iv_id):
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"{p}/id", message="required non-empty string"))
        elif str(iv_id) in seen_ids:
            issues.append(issue("DUPLICATE_ID", artifact=artifact_name, pointer=f"{p}/id", actual=iv_id))
        else:
            seen_ids.add(str(iv_id))

        target = raw.get("target")
        if not nonempty_str(target):
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"{p}/target", message="required non-empty string"))
        elif str(target) not in node_ids:
            issues.append(issue("UNKNOWN_REF", artifact=artifact_name, pointer=f"{p}/target", actual=target))

        op = raw.get("op")
        if op is None or (isinstance(op, str) and not op.strip()):
            if formula_version == FORMULA_VERSION_2_2:
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        artifact=artifact_name,
                        pointer=f"{p}/op",
                        message="op is required in formula_version 2.2.0 ('set', 'add', or 'multiply')",
                    )
                )
            else:
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        artifact=artifact_name,
                        pointer=f"{p}/op",
                        severity="warning",
                        message="intervention omits explicit op; legacy engine defaults to 'set' (required in 2.2.0 and schema)",
                    )
                )
        elif not isinstance(op, str) or op not in INTERVENTION_OPS:
            issues.append(
                issue(
                    "ENUM",
                    artifact=artifact_name,
                    pointer=f"{p}/op",
                    expected=sorted(INTERVENTION_OPS),
                    actual=op,
                )
            )

        if "value" not in raw or raw.get("value") is None:
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"{p}/value", message="required"))
        else:
            refuse_string_number(raw.get("value"), f"{p}/value", issues)

        start_tick = raw.get("start_tick")
        start_tick_valid = False
        if "start_tick" not in raw or start_tick is None:
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"{p}/start_tick", message="required"))
        elif isinstance(start_tick, str):
            issues.append(
                issue(
                    "COERCION_REFUSED",
                    artifact=artifact_name,
                    pointer=f"{p}/start_tick",
                    message="string cannot be coerced to integer",
                    actual=start_tick,
                )
            )
        elif not is_int(start_tick) or start_tick < 0:
            issues.append(
                issue(
                    "RANGE",
                    artifact=artifact_name,
                    pointer=f"{p}/start_tick",
                    message="must be integer >= 0",
                    actual=start_tick,
                )
            )
        else:
            start_tick_valid = True

        end_tick = raw.get("end_tick")
        if "end_tick" in raw and end_tick is not None:
            if isinstance(end_tick, str):
                issues.append(
                    issue(
                        "COERCION_REFUSED",
                        artifact=artifact_name,
                        pointer=f"{p}/end_tick",
                        message="string cannot be coerced to integer",
                        actual=end_tick,
                    )
                )
            elif not is_int(end_tick) or end_tick < 0:
                issues.append(
                    issue(
                        "RANGE",
                        artifact=artifact_name,
                        pointer=f"{p}/end_tick",
                        message="must be integer >= 0 or null",
                        actual=end_tick,
                    )
                )
            elif start_tick_valid and end_tick <= start_tick:
                issues.append(
                    issue(
                        "RANGE",
                        artifact=artifact_name,
                        pointer=f"{p}/end_tick",
                        message="end_tick must be greater than start_tick",
                        actual=end_tick,
                    )
                )

        release_policy = raw.get("release_policy")
        if "release_policy" in raw and release_policy is not None:
            if not isinstance(release_policy, str) or release_policy not in INTERVENTION_RELEASE_POLICIES:
                issues.append(
                    issue(
                        "ENUM",
                        artifact=artifact_name,
                        pointer=f"{p}/release_policy",
                        expected=sorted(INTERVENTION_RELEASE_POLICIES),
                        actual=release_policy,
                    )
                )
            elif release_policy == "reset_baseline":
                effective_op = (
                    op
                    if isinstance(op, str) and op in INTERVENTION_OPS
                    else ("set" if op is None and formula_version != FORMULA_VERSION_2_2 else None)
                )
                if effective_op is not None and effective_op != "set":
                    issues.append(
                        issue(
                            "SCHEMA",
                            artifact=artifact_name,
                            pointer=f"{p}/release_policy",
                            message="release_policy 'reset_baseline' requires op == 'set'",
                            actual=op,
                        )
                    )
                if nonempty_str(target) and str(target) in node_scales and node_scales[str(target)] != "stock":
                    issues.append(
                        issue(
                            "SCHEMA",
                            artifact=artifact_name,
                            pointer=f"{p}/release_policy",
                            message="release_policy 'reset_baseline' is only valid for stock targets",
                            actual=node_scales[str(target)],
                        )
                    )

    return _check("interventions", issues, {"interventions": len(seen_ids)})


def validate_trace(
    rows: list[dict[str, Any]],
    node_ids: set[str],
    edge_by_id: dict[str, dict[str, Any]],
    evidence_ids: set[str],
    manifest: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]] | None = None,
) -> CheckResult:
    issues: list[Issue] = []
    if not rows:
        issues.append(issue("TRACE_EMPTY", artifact="propagation_trace", message="requires at least one row"))
        return _check("trace", issues)
    steps: list[int] = []
    prev_time = None
    frame = _mapping(manifest.get("temporal_frame"))
    start = parse_time(frame.get("simulation_start"))
    end = parse_time(frame.get("simulation_end"))
    previous_hash: str | None = None
    trace_formula_versions: set[str] = set()
    for idx, row in enumerate(rows):
        p = f"/propagation_trace/{idx}"
        if not isinstance(row, dict):
            issues.append(issue("TYPE", pointer=p, message="trace row must be object"))
            continue
        reject_unknown_fields(row, TRACE_ROW_FIELDS, p, issues)
        step = row.get("step")
        if not isinstance(step, int) or isinstance(step, bool) or step < 1:
            issues.append(issue("TRACE_STEP", pointer=f"{p}/step", message="step must be positive int", actual=step))
        else:
            steps.append(step)
        row_formula_version = row.get("formula_version")
        if row_formula_version not in SUPPORTED_FORMULA_VERSIONS:
            issues.append(
                issue(
                    "SCHEMA",
                    pointer=f"{p}/formula_version",
                    message="unsupported trace formula version",
                    expected=list(SUPPORTED_FORMULA_VERSIONS),
                    actual=row_formula_version,
                )
            )
        else:
            trace_formula_versions.add(str(row_formula_version))
        if "input_effect" not in row and "input_change" not in row:
            issues.append(issue("MISSING_FIELD", pointer=p, message="trace row requires input_effect or input_change"))
        sample_refs = row.get("sample_refs")
        if not isinstance(sample_refs, list) or not sample_refs or not all(nonempty_str(ref) for ref in sample_refs):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/sample_refs", message="requires non-empty sample reference array"))
        eid = row.get("edge_id")
        edge = edge_by_id.get(str(eid)) if eid else None
        if eid not in edge_by_id:
            issues.append(issue("UNKNOWN_REF", pointer=f"{p}/edge_id", actual=eid))
        for ep in ("from", "to"):
            if row.get(ep) not in node_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/{ep}", actual=row.get(ep)))
        t = parse_time(row.get("time"))
        if t is None:
            issues.append(issue("TRACE_TIME", pointer=f"{p}/time", message="invalid time"))
        else:
            if prev_time and t < prev_time:
                issues.append(issue("TRACE_TIME", pointer=f"{p}/time", message="time must not reverse"))
            prev_time = t
            if start and end and not (start <= t <= end):
                issues.append(issue("TRACE_TIME", pointer=f"{p}/time", message="outside simulation window"))
            if edge is not None and nodes_by_id is not None:
                source_node = nodes_by_id.get(str(edge.get("from")))
                source_time = parse_time(source_node.get("time")) if isinstance(source_node, dict) else None
                lag = edge.get("lag_distribution")
                if source_time and isinstance(lag, dict):
                    lower = lag.get("min", lag.get("fixed"))
                    lower_seconds = parse_duration_seconds(lower)
                    if lower_seconds is not None and t < source_time + timedelta(seconds=lower_seconds):
                        issues.append(
                            issue(
                                "TRACE_TIME",
                                pointer=f"{p}/time",
                                message="trace effect occurs before edge lag lower bound",
                                expected=(source_time + timedelta(seconds=lower_seconds)).isoformat(),
                                actual=row.get("time"),
                            )
                        )
        issues.extend(replay_trace_row(row, edge, node_ids, set(edge_by_id), pointer=p))
        for r in ensure_list(row.get("evidence_ids")):
            if r not in evidence_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/evidence_ids", actual=r))
        chain = row.get("hash_chain")
        if not isinstance(chain, str) or re.fullmatch(r"[0-9a-f]{64}", chain) is None:
            issues.append(issue("SCHEMA", pointer=f"{p}/hash_chain", message="requires lowercase SHA-256 hash"))
        else:
            payload = dict(row)
            payload.pop("hash_chain", None)
            expected_chain = canonical_hash({"previous_hash": previous_hash, "row": payload})
            if chain != expected_chain:
                issues.append(
                    issue(
                        "REPLAY_MISMATCH",
                        pointer=f"{p}/hash_chain",
                        message="trace hash chain mismatch",
                        expected=expected_chain,
                        actual=chain,
                    )
                )
            previous_hash = chain
    if steps:
        if len(steps) != len(set(steps)):
            issues.append(issue("TRACE_STEP", message="steps must be unique", actual=steps))
        expected = list(range(1, len(rows) + 1))
        if steps != expected:
            issues.append(issue("TRACE_STEP", message="steps must be ordered and continuous from 1", expected=expected, actual=steps))
    if len(trace_formula_versions) > 1:
        issues.append(issue("SCHEMA", pointer="/propagation_trace", message="a trace cannot mix formula versions", actual=sorted(trace_formula_versions)))
    manifest_formula_version = manifest.get("formula_version")
    if (
        manifest_formula_version in SUPPORTED_FORMULA_VERSIONS
        and trace_formula_versions
        and trace_formula_versions != {str(manifest_formula_version)}
    ):
        issues.append(
            issue(
                "TRACK_MISMATCH",
                pointer="/propagation_trace/formula_version",
                message="trace formula version must match the simulation manifest",
                expected=manifest_formula_version,
                actual=sorted(trace_formula_versions),
            )
        )
    return _check(
        "trace",
        issues,
        {
            "trace_rows": len(rows),
            "formula_version": next(iter(trace_formula_versions), FORMULA_VERSION),
        },
    )


def validate_actors(
    actors: list[Any],
    node_ids: set[str],
    evidence_ids: set[str],
    nodes: list[Any],
    manifest: dict[str, Any],
) -> tuple[CheckResult, set[str]]:
    issues: list[Issue] = []
    ids: set[str] = set()
    node_types = {str(n.get("id")): n.get("type") for n in nodes if isinstance(n, dict)}
    likelihood = manifest.get("likelihood_mode")
    raw_artifact_paths = manifest.get("artifact_paths")
    artifact_paths = raw_artifact_paths if isinstance(raw_artifact_paths, dict) else {}
    for idx, raw in enumerate(actors):
        p = f"/actors/{idx}"
        if not isinstance(raw, dict):
            issues.append(issue("TYPE", pointer=p, message="must be object"))
            continue
        reject_unknown_fields(raw, ACTOR_FIELDS, p, issues)
        aid = raw.get("id")
        if not nonempty_str(aid):
            issues.append(issue("EMPTY_ID", pointer=f"{p}/id", message="empty"))
        elif str(aid) in ids:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/id", actual=aid))
        else:
            ids.add(str(aid))
            if not has_id_prefix(aid, "actor"):
                issues.append(issue("SCHEMA", pointer=f"{p}/id", message="must use actor: prefix", actual=aid))
        for required in ("id", "person_node", "public_role", "scope_note", "materiality", "subject_class", "evidence_ids"):
            if required not in raw:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/{required}", message="required"))
        person = raw.get("person_node")
        if not nonempty_str(person):
            issues.append(issue("TYPE", pointer=f"{p}/person_node", message="must be a node ID"))
        elif person not in node_ids:
            issues.append(issue("UNKNOWN_REF", pointer=f"{p}/person_node", actual=person))
        elif node_types.get(str(person)) != "entity":
            issues.append(issue("PERSON_NODE", pointer=f"{p}/person_node", message="must reference entity node", actual=person))
        mat = raw.get("materiality")
        if not isinstance(mat, str) or mat not in MATERIALITY:
            # typo or invalid — hard fail
            issues.append(issue("MATERIALITY", pointer=f"{p}/materiality", message="must be material|non_material", actual=mat))
        sc = raw.get("subject_class")
        if sc is not None and (not isinstance(sc, str) or sc not in SUBJECT_CLASS):
            issues.append(issue("SUBJECT_CLASS", pointer=f"{p}/subject_class", actual=sc))
        actor_basis = raw.get("actor_basis", "evidence" if raw.get("evidence_ids") else "assumption")
        if "actor_basis" not in raw:
            # Schema 2.1 writes actor_basis explicitly; inference stays the
            # dual-read behavior for 2.0 artifacts and is annotated, not fatal.
            issues.append(
                issue(
                    "ACTOR_BASIS_INFERRED",
                    severity="warning",
                    pointer=f"{p}/actor_basis",
                    message="actor_basis missing; inferred from evidence_ids",
                    actual=actor_basis,
                )
            )
        if actor_basis not in {"evidence", "mixed", "assumption"}:
            issues.append(issue("ENUM", pointer=f"{p}/actor_basis", actual=actor_basis))
        assumptions = raw.get("assumptions")
        if assumptions is not None and (
            not isinstance(assumptions, list)
            or not all(isinstance(value, str) and value.strip() for value in assumptions)
        ):
            issues.append(issue("TYPE", pointer=f"{p}/assumptions", message="must be a string array"))
        actor_evidence = raw.get("evidence_ids")
        if not isinstance(actor_evidence, list):
            issues.append(issue("TYPE", pointer=f"{p}/evidence_ids", message="must be an array"))
        else:
            for ref in actor_evidence:
                if not nonempty_str(ref):
                    issues.append(issue("TYPE", pointer=f"{p}/evidence_ids", actual=ref))
                elif ref not in evidence_ids:
                    issues.append(issue("UNKNOWN_REF", pointer=f"{p}/evidence_ids", actual=ref))
        if actor_basis == "evidence" and isinstance(actor_evidence, list) and not actor_evidence:
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/evidence_ids", message="evidence actor basis requires evidence"))
        if actor_basis in {"mixed", "assumption"} and not assumptions and not raw.get("uncertainty_factors"):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/assumptions", message="assumption-based actor requires assumptions or explicit unknowns"))
        privacy = privacy_intake(
            subject_class=str(sc) if isinstance(sc, str) else "unknown",
            living_status=str(raw.get("living_status") or "unknown"),
            public_role_anchor=str(raw.get("public_role") or ""),
            evidence_ids=[str(value) for value in actor_evidence] if isinstance(actor_evidence, list) else [],
            payload=raw,
        )
        for raw_issue in privacy.get("issues") or []:
            if isinstance(raw_issue, dict):
                issues.append(
                    issue(
                        str(raw_issue.get("code") or "ASSUMPTION_PROVENANCE"),
                        severity=str(raw_issue.get("severity") or "error"),
                        pointer=f"{p}/{raw_issue.get('pointer')}" if raw_issue.get("pointer") else p,
                        message=str(raw_issue.get("message") or "actor privacy intake failed"),
                        actual=raw_issue.get("actual"),
                    )
                )

        # Nested tracks — every object forbids unknown fields (AC2)
        research = raw.get("research_track")
        if actor_basis == "assumption" and research is not None:
            issues.append(
                issue(
                    "HUMAN_TRACK",
                    pointer=f"{p}/research_track",
                    message="assumption-only actor must not include a research track",
                )
            )
        elif isinstance(research, dict):
            reject_unknown_fields(research, RESEARCH_TRACK_FIELDS, f"{p}/research_track", issues)
            for ci, claim in enumerate(ensure_list(research.get("claims"))):
                if isinstance(claim, dict):
                    reject_unknown_fields(claim, RESEARCH_CLAIM_FIELDS, f"{p}/research_track/claims/{ci}", issues)
                    for required in ("id", "claim", "evidence_ids", "confidence", "available_at", "access_basis"):
                        if required not in claim:
                            issues.append(issue("MISSING_FIELD", pointer=f"{p}/research_track/claims/{ci}/{required}", message="required"))
                    unit_interval(claim.get("confidence"), f"{p}/research_track/claims/{ci}/confidence", issues)
                    if parse_time(claim.get("available_at")) is None:
                        issues.append(issue("TEMPORAL_KNOWLEDGE", pointer=f"{p}/research_track/claims/{ci}/available_at", message="must be valid ISO date/time"))
                    claim_evidence = claim.get("evidence_ids")
                    if not isinstance(claim_evidence, list):
                        issues.append(
                            issue(
                                "TYPE",
                                pointer=f"{p}/research_track/claims/{ci}/evidence_ids",
                                message="must be a string array",
                            )
                        )
                    else:
                        for ref in claim_evidence:
                            if not nonempty_str(ref):
                                issues.append(
                                    issue(
                                        "TYPE",
                                        pointer=f"{p}/research_track/claims/{ci}/evidence_ids",
                                        actual=ref,
                                    )
                                )
                            elif ref not in evidence_ids:
                                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/research_track/claims/{ci}/evidence_ids", actual=ref))
        elif mat == "material" and actor_basis in {"evidence", "mixed"}:
            issues.append(
                issue(
                    "HUMAN_TRACK",
                    pointer=f"{p}/research_track",
                    message="material evidence or mixed actor requires a research track",
                )
            )
        elif research is not None:
            issues.append(
                issue(
                    "TYPE",
                    pointer=f"{p}/research_track",
                    message="must be an object",
                )
            )

        roleplay = raw.get("roleplay_track")
        hypothesis_actions: dict[str, str] = {}
        hypothesis_ids: set[str] = set()
        if isinstance(roleplay, dict):
            reject_unknown_fields(roleplay, ROLEPLAY_TRACK_FIELDS, f"{p}/roleplay_track", issues)
            for hi, hyp in enumerate(ensure_list(roleplay.get("hypotheses"))):
                if not isinstance(hyp, dict):
                    continue
                reject_unknown_fields(hyp, ROLEPLAY_HYPOTHESIS_FIELDS, f"{p}/roleplay_track/hypotheses/{hi}", issues)
                for required in ("id", "action", "reasoning", "status", "evidence_ids"):
                    if required not in hyp:
                        issues.append(issue("MISSING_FIELD", pointer=f"{p}/roleplay_track/hypotheses/{hi}/{required}", message="required"))
                hypothesis_id = hyp.get("id")
                action = hyp.get("action")
                if not has_id_prefix(hypothesis_id, "hypothesis"):
                    issues.append(
                        issue(
                            "SCHEMA",
                            pointer=f"{p}/roleplay_track/hypotheses/{hi}/id",
                            message="must use hypothesis: prefix",
                            actual=hypothesis_id,
                        )
                    )
                elif str(hypothesis_id) in hypothesis_ids:
                    issues.append(
                        issue(
                            "DUPLICATE_ID",
                            pointer=f"{p}/roleplay_track/hypotheses/{hi}/id",
                            actual=hypothesis_id,
                        )
                    )
                else:
                    hypothesis_ids.add(str(hypothesis_id))
                    if nonempty_str(action):
                        hypothesis_actions[str(hypothesis_id)] = str(action)
                if ensure_list(hyp.get("evidence_ids")):
                    issues.append(issue("ROLEPLAY_EVIDENCE", pointer=f"{p}/roleplay_track", message="roleplay is not evidence"))
                if any(field in hyp for field in ("probability", "confidence", "relative_weight")):
                    issues.append(
                        issue(
                            "ROLEPLAY_PROBABILITY",
                            pointer=f"{p}/roleplay_track/hypotheses/{hi}",
                            message="roleplay cannot emit probability, confidence, or relative weight",
                        )
                    )
                if hyp.get("status") != "simulation":
                    issues.append(issue("ENUM", pointer=f"{p}/roleplay_track/hypotheses/{hi}/status", message="roleplay hypothesis must be simulation"))
            cutoff = parse_time(roleplay.get("knowledge_cutoff"))
            if cutoff is None:
                issues.append(issue("TEMPORAL_KNOWLEDGE", pointer=f"{p}/roleplay_track/knowledge_cutoff", message="must be valid ISO date/time"))
            if not nonempty_str(roleplay.get("packet_hash")):
                issues.append(issue("TEMPORAL_KNOWLEDGE", pointer=f"{p}/roleplay_track/packet_hash", message="sealed packet hash required"))
        elif mat == "material":
            issues.append(issue("HUMAN_TRACK", pointer=f"{p}/roleplay_track", message="material actor requires sealed roleplay track"))

        decision_graph = raw.get("decision_graph")
        actor_actions: set[str] = set()
        if isinstance(decision_graph, dict):
            reject_unknown_fields(
                decision_graph,
                frozenset({"allowed_actions", "actions"}),
                f"{p}/decision_graph",
                issues,
            )
            if not any(field in decision_graph for field in ("allowed_actions", "actions")):
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        pointer=f"{p}/decision_graph",
                        message="requires allowed_actions or actions",
                    )
                )
            for action_field in ("allowed_actions", "actions"):
                if action_field not in decision_graph:
                    continue
                raw_actions = decision_graph.get(action_field)
                if not isinstance(raw_actions, list) or not raw_actions:
                    issues.append(
                        issue(
                            "TYPE",
                            pointer=f"{p}/decision_graph/{action_field}",
                            message="must be a non-empty array",
                        )
                    )
                    continue
                for action_index, value in enumerate(raw_actions):
                    action_pointer = f"{p}/decision_graph/{action_field}/{action_index}"
                    if action_field == "allowed_actions":
                        action_value = value if nonempty_str(value) else None
                    elif isinstance(value, dict):
                        reject_unknown_fields(
                            value,
                            frozenset({"action"}),
                            action_pointer,
                            issues,
                        )
                        action_value = value.get("action") if nonempty_str(value.get("action")) else None
                    else:
                        action_value = value if nonempty_str(value) else None
                    if action_value is None:
                        issues.append(
                            issue(
                                "TYPE",
                                pointer=action_pointer,
                                message="action must be a non-empty string or action object",
                            )
                        )
                        continue
                    normalized_action = str(action_value)
                    if normalized_action in actor_actions:
                        issues.append(
                            issue(
                                "DUPLICATE_ID",
                                pointer=action_pointer,
                                actual=normalized_action,
                            )
                        )
                    else:
                        actor_actions.add(normalized_action)
        elif decision_graph is not None:
            issues.append(issue("TYPE", pointer=f"{p}/decision_graph", message="must be object"))

        adj = raw.get("adjudication")
        adjudicated_by_action: dict[str, float] = {}
        adjudicated_actions: set[str] = set()
        if isinstance(adj, dict):
            adj_pointer = f"{p}/adjudication"
            reject_unknown_fields(adj, ADJUDICATION_FIELDS, adj_pointer, issues)
            for required in ("method", "calibrated", "results"):
                if required not in adj:
                    issues.append(issue("MISSING_FIELD", pointer=f"{adj_pointer}/{required}", message="required"))
            if not nonempty_str(adj.get("method")):
                issues.append(issue("TYPE", pointer=f"{adj_pointer}/method", message="must be a non-empty string"))
            if "confidence_cap" in adj:
                unit_interval(adj.get("confidence_cap"), f"{adj_pointer}/confidence_cap", issues)
            if "sample_count" in adj:
                sample_count = adj.get("sample_count")
                if not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 1:
                    issues.append(issue("TYPE", pointer=f"{adj_pointer}/sample_count", message="must be a positive integer"))
            if "interval" in adj:
                interval = adj.get("interval")
                if (
                    not isinstance(interval, list)
                    or len(interval) != 2
                    or not all(is_number(value) for value in interval)
                    or not 0.0
                    <= float(cast(int | float, interval[0]))
                    <= float(cast(int | float, interval[1]))
                    <= 1.0
                ):
                    issues.append(
                        issue(
                            "TYPE",
                            pointer=f"{adj_pointer}/interval",
                            message="must be an ordered two-number interval within [0, 1]",
                        )
                    )
            if "calibration_policy_ref" in adj and not nonempty_str(adj.get("calibration_policy_ref")):
                issues.append(issue("TYPE", pointer=f"{adj_pointer}/calibration_policy_ref", message="must be a non-empty string"))
            for list_field in (
                "accepted_hypotheses",
                "rejected_hypotheses",
                "evidence_refs",
                "base_rate_refs",
            ):
                if list_field in adj and (
                    not isinstance(adj.get(list_field), list)
                    or not all(nonempty_str(value) for value in cast(list[Any], adj.get(list_field)))
                ):
                    issues.append(issue("TYPE", pointer=f"{adj_pointer}/{list_field}", message="must be a string array"))
            hypothesis_ref_sets: dict[str, set[str]] = {}
            for list_field in ("accepted_hypotheses", "rejected_hypotheses"):
                raw_refs = adj.get(list_field)
                if raw_refs is None or not isinstance(raw_refs, list):
                    continue
                refs = [str(value) for value in raw_refs if nonempty_str(value)]
                ref_set = set(refs)
                hypothesis_ref_sets[list_field] = ref_set
                if len(refs) != len(ref_set):
                    issues.append(
                        issue(
                            "DUPLICATE_ID",
                            pointer=f"{adj_pointer}/{list_field}",
                            message="hypothesis references must be unique",
                        )
                    )
                for referenced_hypothesis in sorted(ref_set - hypothesis_ids):
                    issues.append(
                        issue(
                            "UNKNOWN_REF",
                            pointer=f"{adj_pointer}/{list_field}",
                            actual=referenced_hypothesis,
                        )
                    )
            overlap = hypothesis_ref_sets.get("accepted_hypotheses", set()) & hypothesis_ref_sets.get(
                "rejected_hypotheses", set()
            )
            for overlapping_hypothesis in sorted(overlap):
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=adj_pointer,
                        message="a hypothesis cannot be both accepted and rejected",
                        actual=overlapping_hypothesis,
                    )
                )
            expected_calibrated = likelihood == "calibrated_probability"
            if not is_bool(adj.get("calibrated")):
                issues.append(issue("TYPE", pointer=f"{adj_pointer}/calibrated", message="must be boolean"))
            elif adj.get("calibrated") is not expected_calibrated:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=f"{adj_pointer}/calibrated",
                        expected=expected_calibrated,
                        actual=adj.get("calibrated"),
                        message="actor adjudication cannot self-authorize a likelihood mode",
                    )
                )
            if expected_calibrated and not nonempty_str(artifact_paths.get("calibration_report")):
                issues.append(
                    issue(
                        "MISSING_ARTIFACT",
                        pointer="manifest.artifact_paths.calibration_report",
                        message="calibrated actor adjudication requires the workspace calibration report",
                    )
                )

            raw_results = adj.get("results")
            if not isinstance(raw_results, list) or not raw_results:
                issues.append(issue("MISSING_FIELD", pointer=f"{adj_pointer}/results", message="requires results"))
                results: list[Any] = []
            else:
                results = raw_results
            total_result_weight = 0.0
            total_result_probability = 0.0
            seen_result_targets: set[str] = set()
            for result_idx, result in enumerate(results):
                result_pointer = f"{adj_pointer}/results/{result_idx}"
                if not isinstance(result, dict):
                    issues.append(issue("TYPE", pointer=result_pointer, message="must be object"))
                    continue
                reject_unknown_fields(result, ADJUDICATION_RESULT_FIELDS, result_pointer, issues)
                for text_field in ("method", "calibration_policy_ref"):
                    if text_field in result and not nonempty_str(result.get(text_field)):
                        issues.append(issue("TYPE", pointer=f"{result_pointer}/{text_field}", message="must be a non-empty string"))
                for list_field in ("evidence_refs", "base_rate_refs"):
                    if list_field in result and (
                        not isinstance(result.get(list_field), list)
                        or not all(nonempty_str(value) for value in cast(list[Any], result.get(list_field)))
                    ):
                        issues.append(issue("TYPE", pointer=f"{result_pointer}/{list_field}", message="must be a string array"))
                if "sample_count" in result:
                    sample_count = result.get("sample_count")
                    if not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 1:
                        issues.append(issue("TYPE", pointer=f"{result_pointer}/sample_count", message="must be a positive integer"))
                if "interval" in result:
                    interval = result.get("interval")
                    if (
                        not isinstance(interval, list)
                        or len(interval) != 2
                        or not all(is_number(value) for value in interval)
                        or not 0.0
                        <= float(cast(int | float, interval[0]))
                        <= float(cast(int | float, interval[1]))
                        <= 1.0
                    ):
                        issues.append(
                            issue(
                                "TYPE",
                                pointer=f"{result_pointer}/interval",
                                message="must be an ordered two-number interval within [0, 1]",
                            )
                        )
                hypothesis_ref = result.get("hypothesis_ref")
                action = result.get("action")
                if nonempty_str(hypothesis_ref):
                    if str(hypothesis_ref) not in hypothesis_actions:
                        issues.append(issue("UNKNOWN_REF", pointer=f"{result_pointer}/hypothesis_ref", actual=hypothesis_ref))
                    resolved_action = hypothesis_actions.get(str(hypothesis_ref))
                    if nonempty_str(action) and resolved_action is not None and action != resolved_action:
                        issues.append(
                            issue(
                                "TRACK_MISMATCH",
                                pointer=f"{result_pointer}/action",
                                expected=resolved_action,
                                actual=action,
                            )
                        )
                elif not nonempty_str(action):
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            pointer=result_pointer,
                            message="result requires hypothesis_ref or action",
                        )
                    )
                    resolved_action = None
                else:
                    resolved_action = str(action)
                if resolved_action is not None and actor_actions and resolved_action not in actor_actions:
                    issues.append(issue("ENUM", pointer=f"{result_pointer}/action", actual=resolved_action))
                if resolved_action is not None:
                    if resolved_action in adjudicated_actions:
                        issues.append(
                            issue(
                                "DUPLICATE_ID",
                                pointer=f"{result_pointer}/action",
                                message="each action may have only one adjudication result",
                                actual=resolved_action,
                            )
                        )
                    else:
                        adjudicated_actions.add(resolved_action)
                target = str(hypothesis_ref) if nonempty_str(hypothesis_ref) else f"action:{resolved_action}"
                if target in seen_result_targets:
                    issues.append(issue("DUPLICATE_ID", pointer=result_pointer, actual=target))
                else:
                    seen_result_targets.add(target)
                if "likelihood_mode" in result and result.get("likelihood_mode") != likelihood:
                    issues.append(
                        issue(
                            "TRACK_MISMATCH",
                            pointer=f"{result_pointer}/likelihood_mode",
                            expected=likelihood,
                            actual=result.get("likelihood_mode"),
                        )
                    )

                if likelihood == "relative_weight":
                    if result.get("probability") is not None:
                        issues.append(
                            issue(
                                "PROBABILITY_UNCALIBRATED",
                                pointer=f"{result_pointer}/probability",
                                message="relative_weight adjudication cannot emit probability",
                            )
                        )
                    if "relative_weight" not in result:
                        issues.append(issue("MISSING_FIELD", pointer=f"{result_pointer}/relative_weight"))
                    else:
                        value = refuse_string_number(result.get("relative_weight"), f"{result_pointer}/relative_weight", issues)
                        if value is not None:
                            if value <= 0.0:
                                issues.append(issue("RANGE", pointer=f"{result_pointer}/relative_weight", actual=value))
                            else:
                                total_result_weight += value
                                if resolved_action is not None:
                                    adjudicated_by_action[resolved_action] = value
                elif likelihood == "calibrated_probability":
                    if "relative_weight" in result:
                        issues.append(
                            issue(
                                "RELATIVE_WEIGHT_ONLY",
                                pointer=f"{result_pointer}/relative_weight",
                                message="calibrated adjudication cannot mix relative weights",
                            )
                        )
                    if "probability" not in result or result.get("probability") is None:
                        issues.append(issue("MISSING_FIELD", pointer=f"{result_pointer}/probability"))
                    else:
                        value = refuse_string_number(result.get("probability"), f"{result_pointer}/probability", issues)
                        if value is not None:
                            if not 0.0 <= value <= 1.0:
                                issues.append(issue("RANGE", pointer=f"{result_pointer}/probability", actual=value))
                            else:
                                total_result_probability += value
                                if resolved_action is not None:
                                    adjudicated_by_action[resolved_action] = value
                    for metadata_field in ("method", "sample_count", "interval", "calibration_policy_ref"):
                        if metadata_field not in result and metadata_field not in adj:
                            issues.append(
                                issue(
                                    "MISSING_FIELD",
                                    pointer=f"{result_pointer}/{metadata_field}",
                                    message="calibrated adjudication requires metadata",
                                )
                            )
                elif likelihood == "deterministic":
                    for forbidden in ("probability", "relative_weight"):
                        if forbidden in result:
                            issues.append(
                                issue(
                                    "TRACK_MISMATCH",
                                    pointer=f"{result_pointer}/{forbidden}",
                                    message="deterministic adjudication cannot emit likelihood values",
                                )
                            )

            if likelihood == "relative_weight" and not math.isclose(
                total_result_weight, 1.0, rel_tol=0.0, abs_tol=1e-9
            ):
                issues.append(
                    issue(
                        "RELATIVE_WEIGHT_ONLY",
                        pointer=f"{adj_pointer}/results",
                        expected=1.0,
                        actual=total_result_weight,
                        message="adjudication relative weights must sum to 1",
                    )
                )
            if likelihood == "calibrated_probability" and not math.isclose(
                total_result_probability, 1.0, rel_tol=0.0, abs_tol=1e-9
            ):
                issues.append(
                    issue(
                        "PROBABILITY_SUM",
                        pointer=f"{adj_pointer}/results",
                        expected=1.0,
                        actual=total_result_probability,
                    )
                )
        elif mat == "material":
            issues.append(issue("HUMAN_TRACK", pointer=f"{p}/adjudication", message="material actor requires adjudication"))

        responses = raw.get("predicted_responses")
        total_response_weight = 0.0
        total_response_probability = 0.0
        seen_response_actions: set[str] = set()
        for ri, resp in enumerate(ensure_list(responses)):
            response_pointer = f"{p}/predicted_responses/{ri}"
            if not isinstance(resp, dict):
                issues.append(issue("TYPE", pointer=response_pointer, message="must be object"))
                continue
            reject_unknown_fields(resp, PREDICTED_RESPONSE_FIELDS, response_pointer, issues)
            action = resp.get("action")
            if not nonempty_str(action):
                issues.append(issue("MISSING_FIELD", pointer=f"{response_pointer}/action"))
            elif actor_actions and str(action) not in actor_actions:
                issues.append(issue("ENUM", pointer=f"{response_pointer}/action", actual=action))
            elif str(action) in seen_response_actions:
                issues.append(issue("DUPLICATE_ID", pointer=f"{response_pointer}/action", actual=action))
            else:
                seen_response_actions.add(str(action))
            if resp.get("status") != "simulation":
                issues.append(issue("ENUM", pointer=f"{response_pointer}/status", expected="simulation", actual=resp.get("status")))
            if "confidence" in resp:
                unit_interval(resp.get("confidence"), f"{response_pointer}/confidence", issues)
            likelihood_value: float | None = None
            if likelihood == "relative_weight":
                if resp.get("probability") is not None:
                    issues.append(issue("PROBABILITY_UNCALIBRATED", pointer=f"{response_pointer}/probability"))
                if "relative_weight" not in resp:
                    issues.append(issue("MISSING_FIELD", pointer=f"{response_pointer}/relative_weight"))
                else:
                    likelihood_value = refuse_string_number(resp.get("relative_weight"), f"{response_pointer}/relative_weight", issues)
                    if likelihood_value is not None:
                        if likelihood_value <= 0.0:
                            issues.append(issue("RANGE", pointer=f"{response_pointer}/relative_weight", actual=likelihood_value))
                        else:
                            total_response_weight += likelihood_value
            elif likelihood == "calibrated_probability":
                if "relative_weight" in resp:
                    issues.append(issue("RELATIVE_WEIGHT_ONLY", pointer=f"{response_pointer}/relative_weight"))
                if "probability" not in resp or resp.get("probability") is None:
                    issues.append(issue("MISSING_FIELD", pointer=f"{response_pointer}/probability"))
                else:
                    likelihood_value = refuse_string_number(resp.get("probability"), f"{response_pointer}/probability", issues)
                    if likelihood_value is not None:
                        if not 0.0 <= likelihood_value <= 1.0:
                            issues.append(issue("RANGE", pointer=f"{response_pointer}/probability", actual=likelihood_value))
                        else:
                            total_response_probability += likelihood_value
            elif likelihood == "deterministic":
                for forbidden in ("probability", "relative_weight"):
                    if forbidden in resp:
                        issues.append(issue("TRACK_MISMATCH", pointer=f"{response_pointer}/{forbidden}"))
            expected_value = adjudicated_by_action.get(str(action))
            if likelihood_value is not None and expected_value is not None and not math.isclose(
                likelihood_value, expected_value, rel_tol=0.0, abs_tol=1e-9
            ):
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=response_pointer,
                        expected=expected_value,
                        actual=likelihood_value,
                        message="predicted response must match adjudication",
                    )
                )
        if isinstance(responses, list) and responses:
            if likelihood == "relative_weight" and not math.isclose(
                total_response_weight, 1.0, rel_tol=0.0, abs_tol=1e-9
            ):
                issues.append(issue("RELATIVE_WEIGHT_ONLY", pointer=f"{p}/predicted_responses", expected=1.0, actual=total_response_weight))
            if likelihood == "calibrated_probability" and not math.isclose(
                total_response_probability, 1.0, rel_tol=0.0, abs_tol=1e-9
            ):
                issues.append(issue("PROBABILITY_SUM", pointer=f"{p}/predicted_responses", expected=1.0, actual=total_response_probability))
        if isinstance(responses, list) and seen_response_actions != adjudicated_actions:
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    pointer=f"{p}/predicted_responses",
                    message="predicted responses must match the adjudicated action set exactly",
                    expected=sorted(adjudicated_actions),
                    actual=sorted(seen_response_actions),
                )
            )
    return _check("actors", issues, {"actors": len(ids)}), ids


def _branch_fingerprint(branch: dict[str, Any]) -> str:
    return canonical_hash(
        {
            "summary": str(branch.get("summary", "")).strip().lower(),
            "causal_trace": sorted(str(item) for item in ensure_list(branch.get("causal_trace"))),
            "end_state": branch.get("end_state"),
            "leading_indicators": branch.get("leading_indicators"),
            "disconfirming_conditions": branch.get("disconfirming_conditions"),
        }
    )


def _branch_similarity(left: dict[str, Any], right: dict[str, Any]) -> float:
    def tokens(branch: dict[str, Any]) -> set[str]:
        raw_end_state = branch.get("end_state")
        end_state = raw_end_state if isinstance(raw_end_state, dict) else {}
        text = " ".join(
            [
                str(branch.get("summary", "")),
                str(end_state.get("summary", "")),
                " ".join(str(item) for item in ensure_list(branch.get("causal_trace"))),
            ]
        ).lower()
        return set(re.findall(r"[a-z0-9:_-]+", text))

    a, b = tokens(left), tokens(right)
    return len(a & b) / len(a | b) if a | b else 1.0


def validate_branches(
    data: Any,
    edge_ids: set[str] | None = None,
    actor_ids: set[str] | None = None,
    evidence_ids: set[str] | None = None,
    manifest: dict[str, Any] | None = None,
    node_ids: set[str] | None = None,
    calibration: dict[str, Any] | None = None,
) -> CheckResult:
    issues: list[Issue] = []
    edge_ids = edge_ids if edge_ids is not None else set()
    actor_ids = actor_ids if actor_ids is not None else set()
    evidence_ids = evidence_ids if evidence_ids is not None else set()
    manifest_dict = manifest if isinstance(manifest, dict) else {}
    if not isinstance(data, dict):
        issues.append(issue("TYPE", artifact="branch_ledger", message="must be object"))
        return _check("branches", issues)
    reject_unknown_fields(data, BRANCH_LEDGER_FIELDS, "branch_ledger", issues)
    for field in ("schema_version", "likelihood_mode", "calibrated", "branches"):
        if field not in data:
            issues.append(
                issue(
                    "MISSING_FIELD",
                    pointer=f"branch_ledger.{field}",
                    message="required by branch-ledger schema 2.0.0",
                )
            )
    if data.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        issues.append(
            issue(
                "SCHEMA",
                pointer="branch_ledger.schema_version",
                expected=list(SUPPORTED_SCHEMA_VERSIONS),
                actual=data.get("schema_version"),
            )
        )
    raw_ledger_likelihood = data.get("likelihood_mode")
    if not isinstance(raw_ledger_likelihood, str) or raw_ledger_likelihood not in {"deterministic", "relative_weight", "calibrated_probability"}:
        issues.append(issue("ENUM", pointer="branch_ledger.likelihood_mode", actual=data.get("likelihood_mode")))
    if not is_bool(data.get("calibrated")):
        issues.append(issue("TYPE", pointer="branch_ledger.calibrated", message="must be boolean"))
    if "tail_coverage" in data and not is_bool(data.get("tail_coverage")):
        issues.append(issue("TYPE", pointer="branch_ledger.tail_coverage", message="must be boolean"))
    manifest_likelihood = manifest_dict.get("likelihood_mode")
    ledger_likelihood = data.get("likelihood_mode")
    if manifest_likelihood != ledger_likelihood:
        issues.append(
            issue(
                "TRACK_MISMATCH",
                pointer="branch_ledger.likelihood_mode",
                expected=manifest_likelihood,
                actual=ledger_likelihood,
                message="manifest and branch ledger likelihood modes must match",
            )
        )
    expected_calibrated = ledger_likelihood == "calibrated_probability"
    if isinstance(data.get("calibrated"), bool) and data.get("calibrated") is not expected_calibrated:
        issues.append(
            issue(
                "TRACK_MISMATCH",
                pointer="branch_ledger.calibrated",
                expected=expected_calibrated,
                actual=data.get("calibrated"),
                message="calibrated flag must match likelihood mode",
            )
        )
    if calibration is None:
        calibration = data.get("calibration")
    if calibration is not None:
        if not isinstance(calibration, dict):
            issues.append(issue("TYPE", pointer="branch_ledger.calibration", message="must be object"))
        else:
            reject_unknown_fields(calibration, CALIBRATION_FIELDS, "branch_ledger.calibration", issues)
            if not expected_calibrated:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer="branch_ledger.calibration",
                        message="calibration metadata is permitted only in calibrated_probability mode",
                    )
                )
    if expected_calibrated:
        if not isinstance(calibration, dict):
            issues.append(issue("MISSING_FIELD", pointer="branch_ledger.calibration", message="calibration metadata required"))
        else:
            for required in (
                "method",
                "sample_count",
                "interval",
                "calibration_policy_ref",
                "model_version",
                "formula_version",
                "model_hash",
                "hindcast_report_ref",
            ):
                if required not in calibration:
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            pointer=f"branch_ledger.calibration.{required}",
                            message="calibrated_probability requires complete ledger-level calibration metadata",
                        )
                    )
            for field in ("method", "calibration_policy_ref", "model_version", "hindcast_report_ref"):
                if field in calibration and not nonempty_str(calibration.get(field)):
                    issues.append(issue("TYPE", pointer=f"branch_ledger.calibration.{field}", message="must be a non-empty string"))
            expected_formula_version = manifest_dict.get(
                "formula_version", LEGACY_FORMULA_VERSION
            )
            if calibration.get("formula_version") != expected_formula_version:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer="branch_ledger.calibration.formula_version",
                        message="calibration formula version must match the simulation manifest",
                        expected=expected_formula_version,
                        actual=calibration.get("formula_version"),
                    )
                )
            sample_count = calibration.get("sample_count")
            if "sample_count" in calibration and (
                not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 1
            ):
                issues.append(
                    issue(
                        "TYPE",
                        pointer="branch_ledger.calibration.sample_count",
                        message="must be a positive integer",
                    )
                )
            interval = calibration.get("interval")
            if "interval" in calibration and (
                not isinstance(interval, list)
                or len(interval) != 2
                or not all(is_number(value) for value in interval)
                or not 0.0
                <= float(cast(int | float, interval[0]))
                <= float(cast(int | float, interval[1]))
                <= 1.0
            ):
                issues.append(
                    issue(
                        "TYPE",
                        pointer="branch_ledger.calibration.interval",
                        message="must be an ordered two-number interval within [0, 1]",
                    )
                )
            model_hash = calibration.get("model_hash")
            if "model_hash" in calibration and (
                not isinstance(model_hash, str) or re.fullmatch(r"[0-9a-f]{64}", model_hash) is None
            ):
                issues.append(issue("SCHEMA", pointer="branch_ledger.calibration.model_hash", message="must be SHA-256"))
        raw_paths = manifest_dict.get("artifact_paths")
        artifact_paths = raw_paths if isinstance(raw_paths, dict) else {}
        if not (nonempty_str(artifact_paths.get("calibration_report")) or nonempty_str(artifact_paths.get("calibration_bundle"))):
            issues.append(
                issue(
                    "MISSING_ARTIFACT",
                    pointer="manifest.artifact_paths.calibration_report",
                    message="calibrated probability requires a calibration report or bundle",
                )
            )
        cal_dict: dict[str, Any] = calibration if isinstance(calibration, dict) else {}
        cal_method = str(cal_dict.get("method", "")).lower()
        cal_target = str(cal_dict.get("target_variable", "")).lower()
        scope_raw = manifest_dict.get("scope")
        manifest_scope: dict[str, Any] = scope_raw if isinstance(scope_raw, dict) else {}
        cal_domain = str(cal_dict.get("domain") or manifest_scope.get("domain", "")).lower()
        cal_horizon = str(cal_dict.get("target_horizon") or manifest_scope.get("target_horizon", "")).lower()
        cal_units = str(cal_dict.get("units") or manifest_scope.get("units", "")).lower()
        metrics_raw = cal_dict.get("metrics")
        cal_metrics: dict[str, Any] = metrics_raw if isinstance(metrics_raw, dict) else {}

        # VAC19: Domain, target, horizon, and unit scope mismatch enforcement
        if cal_domain and manifest_scope.get("domain") and cal_domain != str(manifest_scope.get("domain", "")).lower():
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.calibration.domain",
                    expected=manifest_scope.get("domain"),
                    actual=cal_domain,
                    message="calibration domain does not match simulation manifest domain scope",
                )
            )
        if cal_target and manifest_scope.get("target_variable") and cal_target != str(manifest_scope.get("target_variable", "")).lower():
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.calibration.target_variable",
                    expected=manifest_scope.get("target_variable"),
                    actual=cal_target,
                    message="calibration target_variable does not match simulation manifest target variable scope",
                )
            )
        if cal_horizon and manifest_scope.get("target_horizon") and cal_horizon != str(manifest_scope.get("target_horizon", "")).lower():
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.calibration.target_horizon",
                    expected=manifest_scope.get("target_horizon"),
                    actual=cal_horizon,
                    message="calibration target_horizon does not match simulation manifest horizon scope",
                )
            )
        if cal_units and manifest_scope.get("units") and cal_units != str(manifest_scope.get("units", "")).lower():
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.calibration.units",
                    expected=manifest_scope.get("units"),
                    actual=cal_units,
                    message="calibration units do not match simulation manifest units scope",
                )
            )

        # VAC20: Continuous MAE / point metrics cannot authorize calibrated probability for event branches
        has_prob_score = any(k in cal_metrics for k in ("brier_score", "log_score", "crps"))
        is_point_continuous = ("mae" in cal_metrics or "rmse" in cal_metrics) and not has_prob_score
        eval_type = str(cal_dict.get("evaluation_type", "")).lower()
        if is_point_continuous or "point" in cal_method or eval_type == "point_forecast":
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.likelihood_mode",
                    message="continuous MAE / point forecast calibration does not authorize calibrated_probability for event branch probabilities",
                )
            )

        branches_list = data.get("branches") or []
        branch_domains = {str(b.get("domain")).lower() for b in branches_list if isinstance(b, dict) and b.get("domain")}
        if cal_domain == "economics" and any(d == "geopolitics" for d in branch_domains):
            issues.append(
                issue(
                    "SCOPE_MISMATCH",
                    pointer="branch_ledger.calibration",
                    message="point forecast calibration on economics does not authorize calibrated probability for geopolitics event branches",
                )
            )
    unresolved_mass = 0.0
    if "unresolved_mass" in data:
        parsed_unresolved_mass = refuse_string_number(
            data.get("unresolved_mass"), "branch_ledger.unresolved_mass", issues
        )
        if parsed_unresolved_mass is not None:
            unresolved_mass = parsed_unresolved_mass
            if not 0.0 <= unresolved_mass <= 1.0:
                issues.append(
                    issue(
                        "RANGE",
                        pointer="branch_ledger.unresolved_mass",
                        message="must be within [0, 1]",
                        actual=unresolved_mass,
                    )
                )
    raw_branches = data.get("branches")
    if not isinstance(raw_branches, list):
        issues.append(issue("TYPE", pointer="branch_ledger.branches", message="must be array"))
        branches: list[Any] = []
    else:
        branches = raw_branches
    if not branches:
        issues.append(issue("BRANCH_COUNT", pointer="branch_ledger.branches", message="requires at least one branch"))
    fps: dict[str, tuple[str, dict[str, Any]]] = {}
    branch_ids: set[str] = set()
    likelihood = manifest_dict.get("likelihood_mode") or data.get("likelihood_mode") or "relative_weight"
    total_prob = 0.0
    total_weight = 0.0
    non_stress_count = 0
    tail_branch_count = 0
    for idx, branch in enumerate(branches):
        p = f"/branches/{idx}"
        if not isinstance(branch, dict):
            issues.append(issue("TYPE", pointer=p, message="must be object"))
            continue
        reject_unknown_fields(branch, BRANCH_FIELDS, p, issues)
        if "likelihood_mode" in branch and branch.get("likelihood_mode") != likelihood:
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    pointer=f"{p}/likelihood_mode",
                    expected=likelihood,
                    actual=branch.get("likelihood_mode"),
                )
            )
        if "stress" in branch and not is_bool(branch.get("stress")):
            issues.append(issue("TYPE", pointer=f"{p}/stress", message="must be boolean"))
        if "tail" in branch and not is_bool(branch.get("tail")):
            issues.append(issue("TYPE", pointer=f"{p}/tail", message="must be boolean"))
        if "tail_class" in branch:
            tail_class = branch.get("tail_class")
            if not isinstance(tail_class, str) or tail_class not in TAIL_CLASSES:
                issues.append(issue("ENUM", pointer=f"{p}/tail_class", actual=tail_class))
        if branch.get("tail_class") == "tail_shock" and branch.get("tail") is False:
            issues.append(issue("SCHEMA", pointer=f"{p}/tail", message="tail_shock branch cannot set tail=false"))
        if branch.get("tail") is True or branch.get("stress") is True or branch.get("tail_class") == "tail_shock":
            tail_branch_count += 1
        for required in (
            "id",
            "name",
            "summary",
            "causal_trace",
            "key_decision_points",
            "end_state",
            "leading_indicators",
            "disconfirming_conditions",
            "evidence_ids",
            "confidence",
        ):
            if required not in branch:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/{required}", message="required"))
        fp = _branch_fingerprint(branch)
        bid = str(branch.get("id", idx))
        if not has_id_prefix(branch.get("id"), "branch"):
            issues.append(issue("SCHEMA", pointer=f"{p}/id", message="must use branch: prefix", actual=branch.get("id")))
        if bid in branch_ids:
            issues.append(issue("DUPLICATE_ID", pointer=f"{p}/id", actual=bid))
        branch_ids.add(bid)
        for other_id, (other_fp, other_branch) in fps.items():
            if other_fp == fp:
                issues.append(issue("BRANCH_DUPLICATE", pointer=p, message=f"exact duplicate of {other_id}"))
            elif _branch_similarity(branch, other_branch) >= 0.90:
                issues.append(
                    issue("BRANCH_NEAR_DUPLICATE", severity="warning", pointer=p, message=f"near-duplicate of {other_id}")
                )
        fps[bid] = (fp, branch)
        raw_trace = branch.get("causal_trace")
        if not isinstance(raw_trace, list):
            issues.append(issue("TYPE", pointer=f"{p}/causal_trace", message="must be array"))
            trace_refs: list[Any] = []
        else:
            trace_refs = raw_trace
        for r in trace_refs:
            if not nonempty_str(r):
                issues.append(issue("TYPE", pointer=f"{p}/causal_trace", actual=r))
            elif r not in edge_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/causal_trace", actual=r))
        raw_decisions = branch.get("key_decision_points")
        if not isinstance(raw_decisions, list):
            issues.append(issue("TYPE", pointer=f"{p}/key_decision_points", message="must be array"))
            decision_refs: list[Any] = []
        else:
            decision_refs = raw_decisions
        for r in decision_refs:
            if not nonempty_str(r):
                issues.append(issue("TYPE", pointer=f"{p}/key_decision_points", actual=r))
            elif r not in actor_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/key_decision_points", actual=r))
        end_state = branch.get("end_state")
        if not isinstance(end_state, dict):
            issues.append(issue("TYPE", pointer=f"{p}/end_state", message="must be object"))
        else:
            reject_unknown_fields(end_state, BRANCH_END_STATE_FIELDS, f"{p}/end_state", issues)
            if parse_time(end_state.get("time")) is None:
                issues.append(issue("TEMPORAL_FRAME", pointer=f"{p}/end_state/time", message="must be valid ISO date/time"))
            if not nonempty_str(end_state.get("summary")):
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/end_state/summary", message="required"))
        indicators = branch.get("leading_indicators")
        if not isinstance(indicators, list):
            issues.append(issue("TYPE", pointer=f"{p}/leading_indicators", message="must be array"))
        else:
            if _mapping(manifest_dict.get("temporal_frame")).get("future_projection") is True and not indicators:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/leading_indicators", message="future branch requires monitoring indicators"))
            for indicator_idx, indicator in enumerate(indicators):
                ip = f"{p}/leading_indicators/{indicator_idx}"
                if not isinstance(indicator, dict):
                    issues.append(issue("TYPE", pointer=ip, message="must be object"))
                    continue
                reject_unknown_fields(indicator, LEADING_INDICATOR_FIELDS, ip, issues)
                for field in LEADING_INDICATOR_FIELDS:
                    if not nonempty_str(indicator.get(field)):
                        issues.append(issue("MISSING_FIELD", pointer=f"{ip}/{field}", message="required"))
                indicator_node = indicator.get("node")
                if node_ids is not None:
                    if not nonempty_str(indicator_node):
                        issues.append(issue("TYPE", pointer=f"{ip}/node", actual=indicator_node))
                    elif indicator_node not in node_ids:
                        issues.append(issue("UNKNOWN_REF", pointer=f"{ip}/node", actual=indicator_node))
                if parse_duration_seconds(indicator.get("window")) is None:
                    issues.append(issue("TEMPORAL_FRAME", pointer=f"{ip}/window", message="must be supported ISO duration"))
        disconfirming = branch.get("disconfirming_conditions")
        if not isinstance(disconfirming, list) or (
            _mapping(manifest_dict.get("temporal_frame")).get("future_projection") is True
            and (not disconfirming or not all(nonempty_str(item) for item in disconfirming))
        ):
            issues.append(issue("MISSING_FIELD", pointer=f"{p}/disconfirming_conditions", message="future branch requires non-empty conditions"))
        raw_evidence_refs = branch.get("evidence_ids")
        if not isinstance(raw_evidence_refs, list):
            issues.append(issue("TYPE", pointer=f"{p}/evidence_ids", message="must be array"))
            branch_evidence_refs: list[Any] = []
        else:
            branch_evidence_refs = raw_evidence_refs
        for ref in branch_evidence_refs:
            if not nonempty_str(ref):
                issues.append(issue("TYPE", pointer=f"{p}/evidence_ids", actual=ref))
            elif ref not in evidence_ids:
                issues.append(issue("UNKNOWN_REF", pointer=f"{p}/evidence_ids", actual=ref))
        unit_interval(branch.get("confidence"), f"{p}/confidence", issues)
        manifest_simulation_mode = manifest_dict.get("simulation_mode")
        if (
            manifest_dict.get("schema_version") in SUPPORTED_SCHEMA_VERSIONS
            and isinstance(manifest_simulation_mode, str)
            and manifest_simulation_mode in {"deterministic", "monte_carlo"}
        ):
            derivation = branch.get("derivation")
            if not isinstance(derivation, str) or derivation not in {"analyst_authored", "engine_derived"}:
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        pointer=f"{p}/derivation",
                        message="numerical branches must declare analyst_authored or engine_derived",
                    )
                )
            elif derivation == "analyst_authored" and branch.get("representative_run") is not None:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=f"{p}/representative_run",
                        message="analyst-authored branches cannot claim an engine representative run",
                    )
                )
            elif derivation == "engine_derived" and not nonempty_str(branch.get("representative_run")):
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/representative_run", message="engine-derived branch requires representative run"))
            for lineage_field in ("model_hash", "run_hash"):
                lineage_val = branch.get(lineage_field)
                if lineage_val is not None:
                    if derivation == "analyst_authored":
                        issues.append(
                            issue(
                                "TRACK_MISMATCH",
                                pointer=f"{p}/{lineage_field}",
                                message=f"analyst-authored branches cannot claim engine {lineage_field}",
                            )
                        )
                    elif not isinstance(lineage_val, str) or re.fullmatch(r"[0-9a-f]{64}", lineage_val) is None:
                        issues.append(
                            issue(
                                "SCHEMA",
                                pointer=f"{p}/{lineage_field}",
                                message=f"{lineage_field} must be 64-character lowercase SHA-256 hex",
                                actual=lineage_val,
                            )
                        )
            trace_hash = branch.get("trace_hash")
            if not isinstance(trace_hash, str) or re.fullmatch(r"[0-9a-f]{64}", trace_hash) is None:
                issues.append(issue("MISSING_FIELD", pointer=f"{p}/trace_hash", message="numerical branch requires SHA-256 trace hash"))
        stress = branch.get("stress") is True
        if not stress:
            non_stress_count += 1
        if "unresolved_mass" in branch:
            branch_mass = refuse_string_number(branch.get("unresolved_mass"), f"{p}/unresolved_mass", issues)
            if branch_mass is not None and (
                not 0.0 <= branch_mass <= 1.0
                or not math.isclose(branch_mass, unresolved_mass, rel_tol=0.0, abs_tol=1e-9)
            ):
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=f"{p}/unresolved_mass",
                        expected=unresolved_mass,
                        actual=branch_mass,
                        message="branch unresolved_mass must match the ledger-level value",
                    )
                )
        if likelihood == "relative_weight":
            if "probability" in branch and (not stress or branch.get("probability") is not None):
                issues.append(
                    issue(
                        "PROBABILITY_UNCALIBRATED",
                        pointer=f"{p}/probability",
                        message="relative_weight mode forbids branch probability; only stress branches may carry an explicit null",
                        actual=branch.get("probability"),
                    )
                )
            if "relative_weight" not in branch:
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        pointer=f"{p}/relative_weight",
                        message="every relative_weight branch requires a positive weight",
                    )
                )
            else:
                weight = refuse_string_number(branch.get("relative_weight"), f"{p}/relative_weight", issues)
                if weight is not None:
                    if weight <= 0.0:
                        issues.append(issue("RANGE", pointer=f"{p}/relative_weight", message="must be positive", actual=weight))
                    else:
                        total_weight += weight
        elif likelihood == "calibrated_probability":
            if "relative_weight" in branch:
                issues.append(
                    issue(
                        "RELATIVE_WEIGHT_ONLY",
                        pointer=f"{p}/relative_weight",
                        message="calibrated_probability mode cannot mix relative weights with probabilities",
                    )
                )
            if stress:
                if branch.get("probability") is not None:
                    issues.append(issue("TYPE", pointer=f"{p}/probability", message="stress probability must be null"))
            elif "probability" not in branch or branch.get("probability") is None:
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        pointer=f"{p}/probability",
                        message="every non-stress calibrated branch requires probability",
                    )
                )
            else:
                probability = refuse_string_number(branch.get("probability"), f"{p}/probability", issues)
                if probability is not None:
                    if not 0.0 <= probability <= 1.0:
                        issues.append(
                            issue(
                                "RANGE",
                                pointer=f"{p}/probability",
                                message="must be within [0, 1]",
                                actual=probability,
                            )
                        )
                    else:
                        total_prob += probability
        elif likelihood == "deterministic":
            if "probability" in branch:
                issues.append(
                    issue(
                        "PROBABILITY_UNCALIBRATED",
                        pointer=f"{p}/probability",
                        message="deterministic mode forbids probability fields",
                    )
                )
            if "relative_weight" in branch:
                weight = refuse_string_number(branch.get("relative_weight"), f"{p}/relative_weight", issues)
                if weight is not None and not math.isclose(weight, 1.0, rel_tol=0.0, abs_tol=1e-9):
                    issues.append(
                        issue(
                            "RELATIVE_WEIGHT_ONLY",
                            pointer=f"{p}/relative_weight",
                            expected=1.0,
                            actual=weight,
                            message="an optional deterministic branch weight must be exactly 1",
                        )
                    )
    if likelihood == "relative_weight" and not math.isclose(
        total_weight + unresolved_mass, 1.0, rel_tol=0.0, abs_tol=1e-9
    ):
        issues.append(
            issue(
                "RELATIVE_WEIGHT_ONLY",
                pointer="branch_ledger.branches",
                expected=1.0,
                actual=total_weight + unresolved_mass,
                message="relative weights plus unresolved_mass must sum to 1",
            )
        )
    if likelihood == "calibrated_probability":
        if non_stress_count == 0:
            issues.append(issue("BRANCH_COUNT", pointer="branch_ledger.branches", message="requires a non-stress branch"))
        if not math.isclose(total_prob + unresolved_mass, 1.0, rel_tol=0.0, abs_tol=1e-9):
            issues.append(
                issue(
                    "PROBABILITY_SUM",
                    pointer="branch_ledger.branches",
                    expected=1.0,
                    actual=total_prob + unresolved_mass,
                    message="non-stress probabilities plus unresolved_mass must sum to 1",
                )
            )
    if likelihood == "deterministic":
        if len(branches) != 1 or non_stress_count != 1:
            issues.append(
                issue(
                    "BRANCH_COUNT",
                    pointer="branch_ledger.branches",
                    expected=1,
                    actual=len(branches),
                    message="deterministic likelihood requires exactly one non-stress branch",
                )
            )
        if not math.isclose(unresolved_mass, 0.0, rel_tol=0.0, abs_tol=1e-9):
            issues.append(
                issue(
                    "UNRESOLVED_MASS",
                    pointer="branch_ledger.unresolved_mass",
                    expected=0.0,
                    actual=unresolved_mass,
                    message="deterministic likelihood cannot retain unresolved mass",
                )
            )
    if data.get("tail_coverage") is True and tail_branch_count == 0:
        issues.append(
            issue(
                "MISSING_FIELD",
                pointer="branch_ledger.branches",
                message="tail_coverage=true requires at least one tail or stress branch",
            )
        )
    metrics = {"branches": len(branches), "near_duplicates": sum(1 for i in issues if i.code == "BRANCH_NEAR_DUPLICATE"), "tail_branches": tail_branch_count}
    return _check("branches", issues, metrics)


_CALIBRATED_PROB_MENTION_RE = re.compile(r"\bcalibrated\s+probability\b", re.IGNORECASE)
_CALIBRATED_PROB_NEG_PREFIX_RE = re.compile(
    r"(?:"
    r"\b(?:no|without|not\s+a|not|neither|nor|never|forbids?|forbidden|prohibits?|prohibited|excludes?|omits?)\b"
    r"|\bdoes\s+not\s+(?:claim|use|assign|emit|support|assert|produce)\b"
    r")\s*(?:(?:any|a|the)\s+)?$",
    re.IGNORECASE,
)
_CALIBRATED_PROB_NEG_SUFFIX_RE = re.compile(
    r"^\s*(?:is\s+(?:forbidden|prohibited|unavailable|not\s+(?:claimed|authorized|used|enabled|permitted|supported))|"
    r"are\s+(?:forbidden|prohibited|unavailable|not\s+(?:claimed|authorized|used|enabled|permitted|supported))|"
    r"(?:forbidden|prohibited|unavailable|disclaimed|omitted|claimed\s+only\s+when))",
    re.IGNORECASE,
)


def _has_affirmative_calibrated_probability(text: str) -> bool:
    for match in _CALIBRATED_PROB_MENTION_RE.finditer(text):
        start_clause = max(
            text.rfind(".", 0, match.start()),
            text.rfind(";", 0, match.start()),
            text.rfind("\n", 0, match.start()),
            text.rfind("!", 0, match.start()),
            text.rfind("?", 0, match.start()),
        ) + 1
        prefix = text[start_clause : match.start()]
        end_candidates = [pos for sep in (".", ";", "\n", "!", "?") if (pos := text.find(sep, match.end())) != -1]
        end_clause = min(end_candidates) if end_candidates else len(text)
        suffix = text[match.end() : end_clause]
        if _CALIBRATED_PROB_NEG_PREFIX_RE.search(prefix) or _CALIBRATED_PROB_NEG_SUFFIX_RE.search(suffix):
            continue
        return True
    return False


def validate_report(
    text: str,
    manifest: dict[str, Any],
    required: bool,
    *,
    calibration_verified: bool = False,
) -> CheckResult:
    issues: list[Issue] = []
    if not text.strip():
        issues.append(issue("REPORT_EMPTY", artifact="REPORT.md", message="report empty"))
        return _check("report", issues)
    # Parse heading tree
    heading_matches = list(re.finditer(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", text, re.M))
    headings = [match.group(2).strip().lower() for match in heading_matches]
    expected = list(REPORT_SECTIONS)
    if _mapping(manifest.get("temporal_frame")).get("future_projection") is True:
        expected.append("future monitoring and likelihood updates")
    for term in expected:
        match_index = next((idx for idx, heading in enumerate(headings) if term == heading or term in heading), None)
        if match_index is None:
            if required:
                issues.append(issue("REPORT_SECTION", artifact="REPORT.md", message=f"missing section {term!r}"))
            continue
        current = heading_matches[match_index]
        level = len(current.group(1))
        next_start = len(text)
        for candidate in heading_matches[match_index + 1 :]:
            if len(candidate.group(1)) <= level:
                next_start = candidate.start()
                break
        body_stripped = text[current.end() : next_start].strip()
        normalized = re.sub(r"[`*_#>\-\s]", "", body_stripped).lower()
        if not normalized or normalized in {"todo", "tbd", "...", "placeholder", "na", "none"}:
            issues.append(issue("REPORT_EMPTY", artifact="REPORT.md", message=f"empty section {term!r}"))
        elif len(re.findall(r"\w+", body_stripped)) < 3:
            issues.append(issue("REPORT_EMPTY", artifact="REPORT.md", message=f"placeholder section {term!r}"))

    appendix_idx = next((idx for idx, heading in enumerate(headings) if "source appendix" in heading), None)
    if appendix_idx is not None:
        appendix_match = heading_matches[appendix_idx]
        appendix_level = len(appendix_match.group(1))
        appendix_end = len(text)
        for candidate in heading_matches[appendix_idx + 1 :]:
            if len(candidate.group(1)) <= appendix_level:
                appendix_end = candidate.start()
                break
        appendix = text[appendix_match.end() : appendix_end]
        elsewhere = text[: appendix_match.start()] + text[appendix_end:]
        used_refs = set(re.findall(r"\bevidence:[A-Za-z0-9._:-]+", elsewhere))
        appendix_refs = set(re.findall(r"\bevidence:[A-Za-z0-9._:-]+", appendix))
        for missing in sorted(used_refs - appendix_refs):
            issues.append(issue("UNKNOWN_REF", artifact="REPORT.md", pointer="source appendix", message="reported evidence reference missing from appendix", actual=missing))

    cal_mode = manifest.get("likelihood_mode") == "calibrated_probability"
    if (not cal_mode or not calibration_verified) and _has_affirmative_calibrated_probability(text):
        issues.append(
            issue(
                "VERBAL_PROBABILITY_CONTRADICTION",
                artifact="REPORT.md",
                message="narrative report asserts calibrated probability but calibration gate failed or is uncalibrated",
            )
        )
    return _check("report", issues)


def manifest_model_contract_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return only the manifest fields that govern computational model compilation."""
    raw_paths = manifest.get("artifact_paths")
    model_paths = (
        {
            key: raw_paths[key]
            for key in ("nodes", "edges", "interventions")
            if key in raw_paths
        }
        if isinstance(raw_paths, dict)
        else {}
    )
    contract: dict[str, Any] = {
        "schema_version": manifest.get("schema_version"),
        "simulation_id": manifest.get("simulation_id"),
        "formula_version": manifest.get("formula_version"),
        "temporal_frame": manifest.get("temporal_frame"),
        "change_point": manifest.get("change_point"),
        "interventions": manifest.get("interventions"),
        "artifact_paths": model_paths,
    }
    if manifest.get("stochastic_shocks"):
        contract["stochastic_shocks"] = manifest.get("stochastic_shocks")
    return contract


def manifest_integrity_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return the immutable manifest input without self-referential receipt/index fields."""
    payload = dict(manifest)
    payload.pop("artifact_index", None)
    payload.pop("validation_receipt", None)
    payload.pop("quality_receipt", None)
    payload.pop("finalization", None)
    payload.pop("assurance_tier", None)
    return payload


def artifact_integrity_hash(path: Path, relative: str, manifest: dict[str, Any]) -> str:
    if relative.replace("\\", "/") == "simulation-manifest.json":
        return canonical_hash(manifest_integrity_payload(manifest))
    return sha256_file(path)


def _current_schema_digest() -> str:
    schema_dir = Path(__file__).resolve().parents[2] / "schemas"
    hashes: dict[str, str] = {}
    if schema_dir.is_dir():
        for path in sorted(schema_dir.rglob("*.json")):
            hashes[path.relative_to(schema_dir).as_posix()] = sha256_file(path)
    return canonical_hash(hashes)


def validate_stale(
    workspace: Path,
    manifest: dict[str, Any],
    *,
    require_receipts: bool = False,
) -> CheckResult:
    """Dereference receipts and verify every indexed artifact fail-closed."""
    issues: list[Issue] = []
    receipts: dict[str, dict[str, Any]] = {}
    receipt_paths: dict[str, Path] = {}
    committed = isinstance(manifest.get("finalization"), dict) and manifest["finalization"].get("status") == "committed"
    for key in ("validation_receipt", "quality_receipt"):
        reference = manifest.get(key)
        conventional = f"{key.replace('_', '-')}.json"
        relative = reference.get("path") if isinstance(reference, dict) else conventional
        if not nonempty_str(relative):
            issues.append(issue("MISSING_FIELD", pointer=f"manifest.{key}.path", message="receipt path required"))
            continue
        candidate, path_issues = resolve_in_workspace(workspace, str(relative), must_exist=False, require_file=True)
        if path_issues:
            if require_receipts or committed or isinstance(reference, dict):
                issues.extend(path_issues)
            continue
        assert candidate is not None
        if not candidate.exists():
            if require_receipts or committed or isinstance(reference, dict):
                issues.append(issue("MISSING_ARTIFACT", artifact=str(relative), message="finalization receipt missing"))
            continue
        data, load_issues = load_json_secure(candidate)
        issues.extend(load_issues)
        if not isinstance(data, dict):
            if not load_issues:
                issues.append(issue("TYPE", artifact=str(relative), message="receipt must be object"))
            continue
        receipts[key] = data
        receipt_paths[key] = candidate
        if isinstance(reference, dict):
            expected_receipt_hash = reference.get("sha256")
            if not isinstance(expected_receipt_hash, str):
                issues.append(issue("MISSING_FIELD", pointer=f"manifest.{key}.sha256", message="receipt SHA-256 required"))
            else:
                actual_receipt_hash = sha256_file(candidate)
                if actual_receipt_hash != expected_receipt_hash:
                    issues.append(issue("STALE_ARTIFACT", artifact=str(relative), message="receipt hash mismatch", expected=expected_receipt_hash, actual=actual_receipt_hash))

    validation_receipt = receipts.get("validation_receipt")
    quality_receipt = receipts.get("quality_receipt")
    if validation_receipt is not None:
        reject_unknown_fields(
            validation_receipt,
            frozenset(
                {
                    "schema_version",
                    "validator_version",
                    "formula_version",
                    "schema_digest",
                    "bundle_digest",
                    "artifact_hashes",
                    "status",
                    "assurance_status",
                    "created_at",
                    "transaction_id",
                }
            ),
            "validation_receipt",
            issues,
        )
        for field in ("schema_digest", "validator_version", "bundle_digest", "artifact_hashes", "status"):
            if field not in validation_receipt:
                issues.append(issue("MISSING_FIELD", artifact="validation-receipt.json", pointer=field, message="required"))
        if validation_receipt.get("status") != "pass":
            issues.append(issue("VALIDATION_FAILED", artifact="validation-receipt.json", message="receipt status must be pass"))
        if validation_receipt.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            issues.append(issue("SCHEMA", artifact="validation-receipt.json", pointer="schema_version", expected=list(SUPPORTED_SCHEMA_VERSIONS), actual=validation_receipt.get("schema_version")))
        if validation_receipt.get("validator_version") != VALIDATOR_VERSION:
            issues.append(issue("STALE_ARTIFACT", artifact="validation-receipt.json", pointer="validator_version", message="receipt produced by a different validator", expected=VALIDATOR_VERSION, actual=validation_receipt.get("validator_version")))
        if validation_receipt.get("formula_version") not in SUPPORTED_FORMULA_VERSIONS:
            issues.append(issue("STALE_ARTIFACT", artifact="validation-receipt.json", pointer="formula_version", message="unsupported formula version", expected=list(SUPPORTED_FORMULA_VERSIONS), actual=validation_receipt.get("formula_version")))
        expected_schema_digest = _current_schema_digest()
        if validation_receipt.get("schema_digest") != expected_schema_digest:
            issues.append(issue("STALE_ARTIFACT", artifact="validation-receipt.json", pointer="schema_digest", message="schema bundle changed", expected=expected_schema_digest, actual=validation_receipt.get("schema_digest")))
    if quality_receipt is not None and validation_receipt is not None:
        reject_unknown_fields(
            quality_receipt,
            frozenset(
                {
                    "schema_version",
                    "validation_receipt_hash",
                    "artifact_hashes",
                    "assurance_tier",
                    "diagnostic_score",
                    "status",
                    "created_at",
                    "transaction_id",
                }
            ),
            "quality_receipt",
            issues,
        )
        expected_validation_hash = quality_receipt.get("validation_receipt_hash")
        actual_validation_hash = sha256_file(receipt_paths["validation_receipt"])
        if expected_validation_hash != actual_validation_hash:
            issues.append(issue("STALE_ARTIFACT", artifact="quality-receipt.json", pointer="validation_receipt_hash", message="quality receipt does not bind validation receipt", expected=actual_validation_hash, actual=expected_validation_hash))
        if quality_receipt.get("transaction_id") != validation_receipt.get("transaction_id"):
            issues.append(issue("RECEIPT_CHAIN", artifact="quality-receipt.json", pointer="transaction_id", message="receipt transaction mismatch"))
        if manifest.get("assurance_tier") != quality_receipt.get("assurance_tier"):
            issues.append(issue("STALE_ARTIFACT", artifact="simulation-manifest.json", pointer="assurance_tier", message="manifest tier differs from quality receipt", expected=quality_receipt.get("assurance_tier"), actual=manifest.get("assurance_tier")))
        finalization = manifest.get("finalization")
        if isinstance(finalization, dict) and finalization.get("transaction_id") != validation_receipt.get("transaction_id"):
            issues.append(issue("RECEIPT_CHAIN", artifact="simulation-manifest.json", pointer="finalization.transaction_id", message="manifest finalization transaction mismatch"))

    artifact_hashes: dict[str, Any] = {}
    if validation_receipt is not None:
        raw_hashes = validation_receipt.get("artifact_hashes")
        if not isinstance(raw_hashes, dict) or not raw_hashes:
            issues.append(issue("MISSING_FIELD", artifact="validation-receipt.json", pointer="artifact_hashes", message="non-empty object required"))
        else:
            artifact_hashes = raw_hashes
            if validation_receipt.get("bundle_digest") != canonical_hash(raw_hashes):
                issues.append(issue("STALE_ARTIFACT", artifact="validation-receipt.json", pointer="bundle_digest", message="bundle digest mismatch"))
    if quality_receipt is not None:
        quality_hashes = quality_receipt.get("artifact_hashes")
        if quality_hashes != artifact_hashes:
            issues.append(issue("STALE_ARTIFACT", artifact="quality-receipt.json", pointer="artifact_hashes", message="quality receipt artifact set differs from validation receipt"))

    index = manifest.get("artifact_index")
    indexed: dict[str, str] = {}
    if index is not None and not isinstance(index, list):
        issues.append(issue("TYPE", pointer="manifest.artifact_index", message="must be array"))
    if isinstance(index, list):
        for idx, entry in enumerate(index):
            if not isinstance(entry, dict):
                issues.append(issue("TYPE", pointer=f"manifest.artifact_index[{idx}]", message="must be object"))
                continue
            rel = entry.get("path")
            expected = entry.get("sha256")
            if not nonempty_str(rel) or not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
                issues.append(issue("SCHEMA", pointer=f"manifest.artifact_index[{idx}]", message="path and SHA-256 required"))
                continue
            if str(rel) in indexed:
                issues.append(issue("DUPLICATE_ID", pointer=f"manifest.artifact_index[{idx}].path", actual=rel))
            indexed[str(rel)] = expected
            resolved, path_issues = resolve_in_workspace(workspace, str(rel), must_exist=True, require_file=True)
            issues.extend(path_issues)
            if resolved is None:
                continue
            try:
                actual = artifact_integrity_hash(resolved, str(rel), manifest)
            except ResourceLimitError as exc:
                issues.append(exc.issue)
                continue
            if actual != expected:
                issues.append(issue("STALE_ARTIFACT", artifact=str(rel), message="artifact index hash mismatch", expected=expected, actual=actual))
            try:
                actual_size = resolved.stat().st_size
            except OSError as exc:
                issues.append(issue("INVALID_ARTIFACT", artifact=str(rel), message=str(exc)))
            else:
                if entry.get("size") != actual_size:
                    issues.append(issue("STALE_ARTIFACT", artifact=str(rel), pointer="size", message="artifact size mismatch", expected=entry.get("size"), actual=actual_size))

    if artifact_hashes and indexed != artifact_hashes:
        issues.append(issue("STALE_ARTIFACT", artifact="simulation-manifest.json", pointer="artifact_index", message="artifact index differs from signed receipt"))
    if committed or require_receipts:
        if not isinstance(index, list) or not index:
            issues.append(issue("MISSING_FIELD", pointer="manifest.artifact_index", message="committed finalization requires non-empty artifact index"))
        for key in ("validation_receipt", "quality_receipt"):
            if key not in receipts:
                issues.append(issue("MISSING_ARTIFACT", artifact=f"{key.replace('_', '-')}.json", message="committed finalization requires receipt"))
    return _check("stale", issues, {"receipts_verified": bool(receipts) and not [i for i in issues if i.severity == "error"]})


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip().replace("Z", "+00:00")
        if len(text) == 10 and text.count("-") == 2:
            text += "T00:00:00+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _recompute_calibration_metrics(
    predictions: list[float],
    actuals: list[float],
    baseline_predictions: list[float] | None = None,
    *,
    horizon_periods: int = 1,
) -> dict[str, Any]:
    if not predictions or not actuals or len(predictions) != len(actuals):
        return {
            "case_count": len(predictions),
            "unique_case_count": len(predictions),
            "effective_sample_size": float(len(predictions)),
            "candidate_metrics": {"mae": 0.0, "rmse": 0.0},
            "baseline_metrics": {"mae": 0.0, "rmse": 0.0},
            "paired_difference": {"delta_mae": 0.0, "delta_rmse": 0.0},
            "beats_baseline": False,
        }
    n = len(predictions)
    errors = [float(p) - float(a) for p, a in zip(predictions, actuals, strict=True)]
    cand_mae = sum(abs(e) for e in errors) / n
    cand_rmse = math.sqrt(sum(e * e for e in errors) / n)

    has_baseline = bool(baseline_predictions is not None and len(baseline_predictions) == n)
    if has_baseline and baseline_predictions is not None:
        b_errors = [float(bp) - float(a) for bp, a in zip(baseline_predictions, actuals, strict=True)]
        base_mae = sum(abs(be) for be in b_errors) / n
        base_rmse = math.sqrt(sum(be * be for be in b_errors) / n)
        delta_mae = cand_mae - base_mae
        delta_rmse = cand_rmse - base_rmse
        base_metrics: dict[str, Any] = {"mae": round(base_mae, 6), "rmse": round(base_rmse, 6)}
        paired_diff: dict[str, Any] = {
            "delta_mae": round(delta_mae, 6),
            "delta_rmse": round(delta_rmse, 6),
        }
        beats_baseline = (cand_mae < base_mae) and (cand_rmse <= base_rmse)
    else:
        base_metrics = {"mae": float("inf"), "rmse": float("inf")}
        paired_diff = {"delta_mae": float("inf"), "delta_rmse": float("inf")}
        beats_baseline = False

    cand_metrics: dict[str, Any] = {"mae": round(cand_mae, 6), "rmse": round(cand_rmse, 6)}
    is_binary = all(a in (0.0, 1.0) for a in actuals) and all(0.0 <= p <= 1.0 for p in predictions)
    if is_binary:
        brier = sum((p - a) ** 2 for p, a in zip(predictions, actuals, strict=True)) / n
        log_score = -sum(
            a * math.log(max(p, 1e-15)) + (1.0 - a) * math.log(max(1.0 - p, 1e-15))
            for p, a in zip(predictions, actuals, strict=True)
        ) / n
        cand_metrics["brier_score"] = round(brier, 6)
        cand_metrics["log_score"] = round(log_score, 6)
        if has_baseline and baseline_predictions is not None:
            base_brier = sum((bp - a) ** 2 for bp, a in zip(baseline_predictions, actuals, strict=True)) / n
            base_log_score = -sum(
                a * math.log(max(bp, 1e-15)) + (1.0 - a) * math.log(max(1.0 - bp, 1e-15))
                for bp, a in zip(baseline_predictions, actuals, strict=True)
            ) / n
            base_metrics["brier_score"] = round(base_brier, 6)
            base_metrics["log_score"] = round(base_log_score, 6)

    if horizon_periods > 1 and n > horizon_periods:
        effective_n = max(1.0, round(float(n) / float(horizon_periods), 2))
    else:
        effective_n = float(n)

    return {
        "case_count": n,
        "unique_case_count": n,
        "effective_sample_size": effective_n,
        "candidate_metrics": cand_metrics,
        "baseline_metrics": base_metrics,
        "paired_difference": paired_diff,
        "beats_baseline": beats_baseline,
    }


def validate_calibration_artifacts(
    workspace: Path,
    manifest: dict[str, Any],
    calibration_data: dict[str, Any],
    model_digest: str | None,
    model_formula_version: str,
    model: dict[str, Any] | None,
    issues: list[Issue],
    *,
    artifact_name: str = "calibration_report",
) -> dict[str, Any]:
    """Validate empirical calibration bundle/report with independent metric recomputation."""
    is_bundle = "bundle_id" in calibration_data or "policy_manifest" in calibration_data

    # Self-hash verification
    hash_key = "report_hash" if "report_hash" in calibration_data else "bundle_hash" if "bundle_hash" in calibration_data else None
    if hash_key:
        declared_hash = calibration_data.get(hash_key)
        body = {k: v for k, v in calibration_data.items() if k not in ("report_hash", "bundle_hash")}
        if declared_hash != canonical_hash(body):
            issues.append(issue("STALE_ARTIFACT", artifact=artifact_name, pointer=hash_key, message=f"{artifact_name} hash mismatch"))

    # Required fields check
    if is_bundle:
        bundle_required = (
            "schema_version",
            "bundle_id",
            "domain",
            "target_variable",
            "target_horizon",
            "temporal_cutoff",
            "policy_manifest",
            "dataset_snapshots",
            "per_case_predictions",
            "realized_outcomes",
            "recomputed_metrics",
            "uncertainty_bounds",
            "temporal_leakage_audit",
            "assurance_status",
        )
        for field in bundle_required:
            if field not in calibration_data:
                issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=field, message="required"))
    else:
        summary_required = (
            "schema_version",
            "status",
            "policy_locked",
            "model_version",
            "formula_version",
            "model_hash",
            "config_hash",
            "policy_hash",
            "hindcast_digest",
            "outcome_digest",
            "case_count",
            "unique_case_count",
            "metrics",
            "beats_baseline",
            "report_hash",
        )
        for field in summary_required:
            if field not in calibration_data:
                issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=field, message="required"))
        for field in ("model_hash", "config_hash", "policy_hash", "hindcast_digest", "outcome_digest"):
            val = calibration_data.get(field)
            if not isinstance(val, str) or re.fullmatch(r"[0-9a-f]{64}", val) is None:
                issues.append(issue("SCHEMA", artifact=artifact_name, pointer=field, message="SHA-256 required"))

    # Field types validation (VAC05)
    if "case_count" in calibration_data:
        cc = calibration_data.get("case_count")
        if not isinstance(cc, int) or isinstance(cc, bool) or cc < 0:
            issues.append(issue("TYPE", artifact=artifact_name, pointer="case_count", actual=cc, message="case_count must be a non-negative integer"))
    if "unique_case_count" in calibration_data:
        ucc = calibration_data.get("unique_case_count")
        if not isinstance(ucc, int) or isinstance(ucc, bool) or ucc < 0:
            issues.append(issue("TYPE", artifact=artifact_name, pointer="unique_case_count", actual=ucc, message="unique_case_count must be a non-negative integer"))
    if "beats_baseline" in calibration_data:
        bb = calibration_data.get("beats_baseline")
        if not isinstance(bb, bool):
            issues.append(issue("TYPE", artifact=artifact_name, pointer="beats_baseline", actual=bb, message="beats_baseline must be boolean"))
    if "policy_locked" in calibration_data:
        pl = calibration_data.get("policy_locked")
        if not isinstance(pl, bool):
            issues.append(issue("TYPE", artifact=artifact_name, pointer="policy_locked", actual=pl, message="policy_locked must be boolean"))

    # Model and formula binding (A12, A19)
    cal_formula = str(calibration_data.get("formula_version", ""))
    if cal_formula and cal_formula != model_formula_version:
        issues.append(
            issue(
                "REPLAY_MISMATCH",
                artifact=artifact_name,
                pointer="formula_version",
                message="calibration formula version differs from the compiled model",
                expected=model_formula_version,
                actual=cal_formula,
            )
        )
    if model is not None and calibration_data.get("model_version") and calibration_data.get("model_version") != model.get("model_version"):
        issues.append(
            issue(
                "REPLAY_MISMATCH",
                artifact=artifact_name,
                pointer="model_version",
                message="calibration model version differs from the compiled model",
                expected=model.get("model_version"),
                actual=calibration_data.get("model_version"),
            )
        )
    if model_digest is not None and calibration_data.get("model_hash") and calibration_data.get("model_hash") != model_digest:
        issues.append(
            issue(
                "REPLAY_MISMATCH",
                artifact=artifact_name,
                pointer="model_hash",
                message="calibration/model hash mismatch",
                expected=model_digest,
                actual=calibration_data.get("model_hash"),
            )
        )

    # Legacy schema 2.0 vs formula 2.1 check (A19)
    manifest_formula = str(manifest.get("formula_version", LEGACY_FORMULA_VERSION))
    if str(calibration_data.get("schema_version")) == "2.0.0" and cal_formula == "2.0.0" and manifest_formula == "2.1.0":
        issues.append(
            issue(
                "TRACK_MISMATCH",
                artifact=artifact_name,
                pointer="formula_version",
                message="legacy schema 2.0 calibration artifacts cannot be promoted to formula 2.1 without explicit migration",
                expected="2.1.0",
                actual="2.0.0",
            )
        )

    # Metrics empty check (A01, F03, RV2-05)
    declared_metrics = calibration_data.get("metrics")
    if (not isinstance(declared_metrics, dict) or len(declared_metrics) == 0) and isinstance(calibration_data.get("recomputed_metrics"), dict):
        rm = calibration_data["recomputed_metrics"]
        cand_m = rm.get("candidate_metrics", {})
        base_m = rm.get("baseline_metrics", {})
        synth_m = {}
        for k in ("mae", "rmse", "brier_score", "log_score"):
            if k in cand_m:
                synth_m[k] = cand_m[k]
        for k in ("mae", "rmse"):
            if k in base_m:
                synth_m[f"baseline_{k}"] = base_m[k]
        if synth_m:
            declared_metrics = synth_m

    if not isinstance(declared_metrics, dict) or len(declared_metrics) == 0:
        issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="metrics", message="calibration metrics cannot be empty ({})"))

    if isinstance(declared_metrics, dict):
        for metric, value in declared_metrics.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                issues.append(issue("TYPE", artifact=artifact_name, pointer=f"metrics/{metric}", message="metrics require finite numbers"))
                declared_metrics = {}
                break

    # Dataset snapshots verification & path containment (A02, A20, VAC03)
    snapshots = calibration_data.get("dataset_snapshots")
    if snapshots is None and "snapshot_list" in calibration_data:
        snapshots = calibration_data.get("snapshot_list")

    # RV2-02: Dataset snapshots required for bundles; summary reports require either snapshots or verified case evidence
    if is_bundle:
        if not isinstance(snapshots, list) or len(snapshots) == 0:
            issues.append(issue("MISSING_ARTIFACT", artifact=artifact_name, pointer="dataset_snapshots", message="dataset_snapshots must be a non-empty list of verified source dataset files"))
    elif snapshots is not None:
        if not isinstance(snapshots, list) or len(snapshots) == 0:
            issues.append(issue("MISSING_ARTIFACT", artifact=artifact_name, pointer="dataset_snapshots", message="snapshot list cannot be empty"))

    if isinstance(snapshots, list):
        for s_idx, snapshot in enumerate(snapshots):
            if not isinstance(snapshot, dict):
                issues.append(issue("TYPE", artifact=artifact_name, pointer=f"dataset_snapshots/{s_idx}", message="snapshot entry must be an object"))
                continue
            file_path_raw = snapshot.get("file_path")
            file_path_str = str(file_path_raw) if nonempty_str(file_path_raw) else ""
            if not file_path_str:
                issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"dataset_snapshots/{s_idx}/file_path", message="file_path required"))
                continue
            try:
                target_p = (workspace / file_path_str).resolve()
                target_p.relative_to(workspace.resolve())
            except (ValueError, Exception):
                issues.append(issue("PATH_ESCAPE", artifact=artifact_name, pointer=f"dataset_snapshots/{s_idx}/file_path", actual=file_path_str, message="path traversal outside workspace forbidden"))
                continue
            if not target_p.is_file() or target_p.stat().st_size == 0:
                issues.append(issue("MISSING_ARTIFACT", artifact=file_path_str, pointer=f"dataset_snapshots/{s_idx}/file_path", message="raw dataset snapshot missing on disk or empty"))
            else:
                actual_sha = sha256_file(target_p)
                declared_sha = str(snapshot.get("sha256_digest", "")).replace("sha256:", "")
                if not declared_sha or actual_sha != declared_sha:
                    issues.append(issue("STALE_ARTIFACT", artifact=file_path_str, pointer=f"dataset_snapshots/{s_idx}/sha256_digest", expected=snapshot.get("sha256_digest"), actual=f"sha256:{actual_sha}", message="dataset snapshot digest mismatch against disk"))

    # Resolve raw hindcast cases (A01, A02, A03, A04, A20)
    resolved_cases: list[dict[str, Any]] = []
    bundle_preds = calibration_data.get("per_case_predictions")
    bundle_outs = calibration_data.get("realized_outcomes")
    if isinstance(bundle_preds, list) and isinstance(bundle_outs, list) and bundle_preds:
        outs_by_id = {str(o.get("case_id")): o for o in bundle_outs if isinstance(o, dict)}
        for p in bundle_preds:
            if isinstance(p, dict):
                cid = str(p.get("case_id"))
                out_obj = outs_by_id.get(cid, {})
                bp_val = p.get("baseline_prediction")
                if bp_val is None:
                    bp_val = out_obj.get("baseline_prediction")
                resolved_cases.append({
                    **p,
                    "case_id": cid,
                    "forecast_origin": p.get("forecast_origin"),
                    "target_period": p.get("target_period"),
                    "model_version": p.get("model_version"),
                    "model_hash": p.get("model_hash"),
                    "model_config_hash": p.get("model_config_hash"),
                    "formula_version": p.get("formula_version"),
                    "point_prediction": p.get("point_prediction"),
                    "baseline_prediction": bp_val,
                    "actual_value": out_obj.get("actual_value"),
                    "official_release_date": out_obj.get("official_release_date"),
                    "is_synthetic": p.get("is_synthetic") or out_obj.get("is_synthetic", False),
                    "evidence": p.get("evidence") or out_obj.get("evidence", []),
                    "inputs": p.get("inputs") or p.get("features"),
                })
    else:
        # Check files on disk
        case_dirs_to_check = [
            workspace / "hindcast",
            workspace / "hindcast_cases",
            workspace / "calibration" / "hindcast",
        ]
        explicit_case_dir = calibration_data.get("hindcast_dir") or manifest.get("artifact_paths", {}).get("hindcast_dir")
        if explicit_case_dir:
            try:
                p_dir = (workspace / str(explicit_case_dir)).resolve()
                p_dir.relative_to(workspace.resolve())
                case_dirs_to_check.insert(0, p_dir)
            except (ValueError, Exception):
                issues.append(issue("PATH_ESCAPE", artifact=artifact_name, pointer="hindcast_dir", actual=str(explicit_case_dir), message="path traversal outside workspace forbidden"))

        case_files: list[Path] = []
        for c_dir in case_dirs_to_check:
            if c_dir.is_dir():
                for f in sorted(c_dir.glob("*.json")):
                    if f.is_file() and f not in case_files:
                        case_files.append(f)
        if not case_files:
            for f in sorted(workspace.rglob("*hindcast*")):
                if f.is_file() and f.suffix == ".json" and f.name not in ("calibration-report.json", "simulation-manifest.json", "replay-report.json", "computational-model.json", "calibration-bundle.json"):
                    case_files.append(f)

        for c_path in case_files:
            try:
                c_path.resolve().relative_to(workspace.resolve())
            except (ValueError, Exception):
                issues.append(issue("PATH_ESCAPE", artifact=str(c_path), message="path traversal outside workspace forbidden"))
                continue
            c_data, c_errs = load_json_secure(c_path)
            if not c_errs and isinstance(c_data, dict):
                resolved_cases.append(c_data)

    if not resolved_cases:
        issues.append(issue("MISSING_ARTIFACT", artifact=artifact_name, pointer="hindcast_digest", message="raw hindcast case files missing on disk"))
    else:
        # Check hindcast_digest
        if "hindcast_digest" in calibration_data:
            actual_hindcast_hash = canonical_hash([canonical_hash(c) for c in resolved_cases])
            if calibration_data.get("hindcast_digest") != actual_hindcast_hash and calibration_data.get("hindcast_digest") != canonical_hash(resolved_cases):
                issues.append(issue("REPLAY_MISMATCH", artifact=artifact_name, pointer="hindcast_digest", expected=actual_hindcast_hash, actual=calibration_data.get("hindcast_digest"), message="hindcast digest mismatch against raw case data"))
        if "outcome_digest" in calibration_data:
            actual_outcome_hash = canonical_hash([c.get("actual_value") if c.get("actual_value") is not None else c.get("observations") for c in resolved_cases])
            if calibration_data.get("outcome_digest") != actual_outcome_hash and calibration_data.get("outcome_digest") != canonical_hash([c.get("observations") for c in resolved_cases]):
                issues.append(issue("REPLAY_MISMATCH", artifact=artifact_name, pointer="outcome_digest", expected=actual_outcome_hash, actual=calibration_data.get("outcome_digest"), message="outcome digest mismatch against ground-truth outcomes"))

    # Case count and duplicate detection (A04, A05)
    raw_case_count = len(resolved_cases)
    declared_case_count = calibration_data.get("case_count")
    if declared_case_count is not None and declared_case_count != raw_case_count:
        issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="case_count", expected=raw_case_count, actual=declared_case_count, message=f"declared case_count ({declared_case_count}) does not match raw cases ({raw_case_count})"))

    if raw_case_count < 30:
        issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="case_count", message="at least 30 cases required"))

    seen_tuples: set[Any] = set()
    seen_ids: set[str] = set()
    seen_obs_ids: set[str] = set()
    has_inflation = False
    for c in resolved_cases:
        cid = str(c.get("case_id", ""))
        if cid in seen_ids:
            issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="case_id", actual=cid, message=f"DUPLICATE_SAMPLE_ID: {cid} appears multiple times"))
            has_inflation = True
        seen_ids.add(cid)

        # VAC14: Explicit duplicate observation ID detection across different cases
        obs_id = c.get("observation_id")
        if obs_id:
            obs_id_str = str(obs_id)
            if obs_id_str in seen_obs_ids:
                has_inflation = True
                issues.append(
                    issue(
                        "PACK_MATURITY",
                        artifact=artifact_name,
                        pointer=f"cases/{cid}/observation_id",
                        actual=obs_id_str,
                        message=f"ARTIFICIAL_SAMPLE_INFLATION: duplicate observation_id '{obs_id_str}' referenced across distinct case IDs",
                    )
                )
            seen_obs_ids.add(obs_id_str)

        # VAC15: Pair target period and target variable with values to avoid falsely flagging equal numbers on different dates
        t_period = str(c.get("target_period", c.get("cutoff", "")))
        t_var = str(c.get("target_variable", ""))
        p_val = c.get("point_prediction")
        if p_val is None and isinstance(c.get("predictions"), dict):
            p_val = tuple(sorted(c["predictions"].items()))
        a_val = c.get("actual_value")
        if a_val is None and isinstance(c.get("observations"), dict):
            a_val = tuple(sorted(c["observations"].items()))
        obs_sig = (t_var, t_period, p_val, a_val)
        if obs_sig in seen_tuples and obs_sig != ("", "", None, None):
            has_inflation = True
            issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="unique_case_count", actual=cid, message="ARTIFICIAL_SAMPLE_INFLATION: identical prediction observations duplicated under different case IDs"))
        seen_tuples.add(obs_sig)

    unique_case_count = len(seen_tuples) if seen_tuples else len(seen_ids)
    declared_unique = calibration_data.get("unique_case_count")
    if declared_unique is not None and declared_unique != unique_case_count:
        issues.append(issue("PACK_MATURITY", artifact=artifact_name, pointer="unique_case_count", expected=unique_case_count, actual=declared_unique, message="all calibration cases must be unique"))

    # Value validation and metric calculation (A06, A07, A14, A16)
    has_malformed = False
    preds_list: list[float] = []
    actuals_list: list[float] = []
    base_preds_list: list[float] = []

    for c in resolved_cases:
        cid = str(c.get("case_id", ""))
        p = c.get("point_prediction")
        if p is None and isinstance(c.get("predictions"), dict):
            fk = sorted(c["predictions"].keys())[0] if c["predictions"] else None
            p = c["predictions"].get(fk) if fk else None
        a = c.get("actual_value")
        if a is None and isinstance(c.get("observations"), dict):
            fk = sorted(c["observations"].keys())[0] if c["observations"] else None
            a = c["observations"].get(fk) if fk else None
        bp = c.get("baseline_prediction")
        if bp is None and isinstance(c.get("baselines"), dict):
            fk = sorted(c["baselines"].keys())[0] if c["baselines"] else None
            bp = c["baselines"].get(fk) if fk else None

        if p is None:
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"cases/{cid}/point_prediction", message="missing prediction value"))
            has_malformed = True
        elif isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(float(p)):
            issues.append(issue("TYPE", artifact=artifact_name, pointer=f"cases/{cid}/point_prediction", actual=p, message="prediction must be a finite number, not boolean, NaN, or Infinity"))
            has_malformed = True

        if a is None:
            issues.append(issue("MISSING_FIELD", artifact=artifact_name, pointer=f"cases/{cid}/actual_value", message="missing realized outcome value"))
            has_malformed = True
        elif isinstance(a, bool) or not isinstance(a, (int, float)) or not math.isfinite(float(a)):
            issues.append(issue("TYPE", artifact=artifact_name, pointer=f"cases/{cid}/actual_value", actual=a, message="actual outcome must be a finite number, not boolean, NaN, or Infinity"))
            has_malformed = True

        # VAC04 / CR04: Baseline prediction is mandatory; never default missing baseline to 0.0
        if bp is None:
            issues.append(
                issue(
                    "MISSING_FIELD",
                    artifact=artifact_name,
                    pointer=f"cases/{cid}/baseline_prediction",
                    message="missing baseline prediction; cannot default missing baseline to 0.0",
                )
            )
        elif isinstance(bp, bool) or not isinstance(bp, (int, float)) or not math.isfinite(float(bp)):
            issues.append(
                issue(
                    "TYPE",
                    artifact=artifact_name,
                    pointer=f"cases/{cid}/baseline_prediction",
                    actual=bp,
                    message="baseline prediction must be a finite number, not boolean, NaN, or Infinity",
                )
            )
        else:
            base_preds_list.append(float(bp))

        if not has_malformed and p is not None and a is not None:
            preds_list.append(float(p))
            actuals_list.append(float(a))

    # Overlapping horizon parsing
    horizon_str = str(calibration_data.get("target_horizon", ""))
    h_match = re.search(r"(\d+)", horizon_str)
    horizon_val = int(h_match.group(1)) if h_match else 1

    recomputed: dict[str, Any] = {}
    recomputed_beats = False
    cand_mae = None
    base_mae = None
    cand_rmse = None
    base_rmse = None
    brier = None
    log_s = None
    if not has_malformed and preds_list and actuals_list:
        valid_base_preds = base_preds_list if len(base_preds_list) == len(preds_list) else None
        recomputed = _recompute_calibration_metrics(
            preds_list,
            actuals_list,
            valid_base_preds,
            horizon_periods=horizon_val,
        )
        recomputed_beats = recomputed.get("beats_baseline", False)
        cand_mae = recomputed["candidate_metrics"]["mae"]
        base_mae = recomputed["baseline_metrics"]["mae"]
        cand_rmse = recomputed["candidate_metrics"].get("rmse")
        base_rmse = recomputed["baseline_metrics"].get("rmse")
        brier = recomputed["candidate_metrics"].get("brier_score")
        log_s = recomputed["candidate_metrics"].get("log_score")

        # VAC06 / CR04: Independent metric recomputation and strict verification across all declared metrics
        if isinstance(declared_metrics, dict):
            if "mae" in declared_metrics:
                dec_mae = float(declared_metrics["mae"])
                if not math.isclose(dec_mae, cand_mae, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.mae",
                            expected=round(cand_mae, 4),
                            actual=dec_mae,
                            message=f"recomputed MAE ({cand_mae:.4f}) differs from summary ({dec_mae})",
                        )
                    )
            if "rmse" in declared_metrics and cand_rmse is not None:
                dec_rmse = float(declared_metrics["rmse"])
                if not math.isclose(dec_rmse, cand_rmse, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.rmse",
                            expected=round(cand_rmse, 4),
                            actual=dec_rmse,
                            message=f"recomputed RMSE ({cand_rmse:.4f}) differs from summary ({dec_rmse})",
                        )
                    )
            if "baseline_mae" in declared_metrics:
                dec_base_mae = float(declared_metrics["baseline_mae"])
                if not math.isclose(dec_base_mae, base_mae, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.baseline_mae",
                            expected=round(base_mae, 4),
                            actual=dec_base_mae,
                            message=f"recomputed baseline MAE ({base_mae:.4f}) differs from summary ({dec_base_mae})",
                        )
                    )
            if "baseline_rmse" in declared_metrics and base_rmse is not None:
                dec_base_rmse = float(declared_metrics["baseline_rmse"])
                if not math.isclose(dec_base_rmse, base_rmse, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.baseline_rmse",
                            expected=round(base_rmse, 4),
                            actual=dec_base_rmse,
                            message=f"recomputed baseline RMSE ({base_rmse:.4f}) differs from summary ({dec_base_rmse})",
                        )
                    )
            if "brier_score" in declared_metrics and brier is not None:
                dec_brier = float(declared_metrics["brier_score"])
                if not math.isclose(dec_brier, brier, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.brier_score",
                            expected=round(brier, 4),
                            actual=dec_brier,
                            message=f"recomputed Brier score ({brier:.4f}) differs from summary ({dec_brier})",
                        )
                    )
            if "log_score" in declared_metrics and log_s is not None:
                dec_log_s = float(declared_metrics["log_score"])
                if not math.isclose(dec_log_s, log_s, rel_tol=1e-3, abs_tol=1e-3):
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact=artifact_name,
                            pointer="metrics.log_score",
                            expected=round(log_s, 4),
                            actual=dec_log_s,
                            message=f"recomputed log-score ({log_s:.4f}) differs from summary ({dec_log_s})",
                        )
                    )

        if calibration_data.get("beats_baseline") is True and not recomputed_beats:
            issues.append(
                issue(
                    "REPLAY_MISMATCH",
                    artifact=artifact_name,
                    pointer="beats_baseline",
                    expected=False,
                    actual=True,
                    message=f"recomputed candidate MAE ({cand_mae:.4f}) does not beat baseline ({base_mae:.4f})",
                )
            )

    # Temporal leakage audit (VAC11, VAC12, VAC13)
    for c in resolved_cases:
        cid = str(c.get("case_id", ""))
        origin_str = c.get("forecast_origin") or c.get("cutoff")
        if not origin_str:
            issues.append(
                issue(
                    "MISSING_FIELD",
                    artifact=artifact_name,
                    pointer=f"cases/{cid}/forecast_origin",
                    message="forecast_origin or cutoff timestamp is mandatory for temporal auditing",
                )
            )
            has_malformed = True
            continue
        origin_dt = _parse_iso_datetime(origin_str)
        if origin_dt is None:
            issues.append(
                issue(
                    "PACKET_CUTOFF",
                    artifact=artifact_name,
                    pointer=f"cases/{cid}/forecast_origin",
                    actual=str(origin_str),
                    message="forecast_origin must be a valid ISO-8601 timestamp with timezone",
                )
            )
            has_malformed = True
            continue
        if not (origin_str.endswith("Z") or ("+" in origin_str[10:] or "-" in origin_str[10:])):
            issues.append(
                issue(
                    "PACKET_CUTOFF",
                    artifact=artifact_name,
                    pointer=f"cases/{cid}/forecast_origin",
                    actual=str(origin_str),
                    message="forecast_origin timestamp lacks required timezone indicator (must include Z or offset)",
                )
            )
            has_malformed = True
            continue

        ev_list = c.get("evidence") or []
        if isinstance(ev_list, list):
            for e_idx, ev in enumerate(ev_list):
                if isinstance(ev, dict):
                    v_str = ev.get("vintage_date") or ev.get("publication_date")
                    v_dt = _parse_iso_datetime(v_str) if v_str else None
                    if v_dt and v_dt > origin_dt:
                        issues.append(
                            issue(
                                "PACKET_CUTOFF",
                                pointer=f"cases/{cid}/evidence/{e_idx}",
                                actual=str(v_str),
                                message="VINTAGE_AFTER_CUTOFF: evidence/dataset vintage post-dates forecast origin (temporal leakage)",
                            )
                        )
                    avail_str = ev.get("available_at") or ev.get("release_date")
                    avail_dt = _parse_iso_datetime(avail_str) if avail_str else None
                    if avail_dt and avail_dt > origin_dt:
                        issues.append(
                            issue(
                                "PACKET_CUTOFF",
                                pointer=f"cases/{cid}/evidence/{e_idx}/available_at",
                                actual=str(avail_str),
                                message="AVAILABLE_AFTER_CUTOFF: evidence availability post-dates forecast origin (look-ahead leakage)",
                            )
                        )
                    if ev.get("access_date") and not ev.get("vintage_date") and ev.get("is_revised"):
                        issues.append(
                            issue(
                                "VINTAGE_LIMITATION",
                                pointer=f"cases/{cid}/evidence/{e_idx}",
                                message="revised dataset lacks point-in-time vintage: access date cannot substitute for vintage date",
                                severity="warning",
                            )
                        )

        rel_str = c.get("official_release_date")
        if not rel_str:
            if manifest.get("likelihood_mode") == "calibrated_probability":
                issues.append(
                    issue(
                        "MISSING_FIELD",
                        pointer=f"cases/{cid}/official_release_date",
                        message="official_release_date is mandatory for realized outcome validation in calibrated probability mode",
                    )
                )
        else:
            rel_dt = _parse_iso_datetime(rel_str)
            if rel_dt and rel_dt < origin_dt:
                issues.append(
                    issue(
                        "PACKET_CUTOFF",
                        pointer=f"cases/{cid}/official_release_date",
                        actual=str(rel_str),
                        message="OUTCOME_BEFORE_ORIGIN: realized outcome was officially released before forecast origin",
                    )
                )

        # VAC13: Feature aggregate future leakage check
        features = c.get("features") or c.get("feature_aggregates") or c.get("inputs")
        if isinstance(features, dict):
            for f_name, f_data in features.items():
                if isinstance(f_data, dict):
                    f_end = f_data.get("window_end") or f_data.get("aggregate_end") or f_data.get("max_date") or f_data.get("as_of")
                    if f_end:
                        f_dt = _parse_iso_datetime(f_end)
                        if f_dt and f_dt > origin_dt:
                            issues.append(
                                issue(
                                    "PACKET_CUTOFF",
                                    pointer=f"cases/{cid}/features/{f_name}/window_end",
                                    actual=str(f_end),
                                    message="FEATURE_AGGREGATE_LEAKAGE: feature aggregate window post-dates forecast origin (future feature leakage)",
                                )
                            )
        w_end = c.get("window_end") or c.get("observation_window_end")
        if w_end:
            w_dt = _parse_iso_datetime(w_end)
            if w_dt and w_dt > origin_dt:
                issues.append(
                    issue(
                        "PACKET_CUTOFF",
                        pointer=f"cases/{cid}/window_end",
                        actual=str(w_end),
                        message="FEATURE_AGGREGATE_LEAKAGE: observation window end post-dates forecast origin",
                    )
                )

    # Policy Commitments & Ex-Post Tampering (VAC01, VAC02, VAC09, VAC10)
    policy_path = workspace / "calibration-policy.json"
    policy_obj = None
    if policy_path.is_file():
        policy_obj, pol_errs = load_json_secure(policy_path)
        if pol_errs or not isinstance(policy_obj, dict):
            issues.append(
                issue(
                    "CORRUPTED_ARTIFACT",
                    artifact="calibration-policy.json",
                    message="failed to parse calibration-policy.json",
                )
            )
            policy_obj = None
    elif isinstance(calibration_data.get("policy_manifest"), dict):
        policy_obj = calibration_data["policy_manifest"]

    # VAC01: Policy is mandatory on disk/workspace
    if policy_obj is None or not isinstance(policy_obj, dict) or len(policy_obj) == 0:
        issues.append(
            issue(
                "MISSING_ARTIFACT",
                artifact="calibration-policy.json",
                pointer="policy_manifest",
                message="calibration-policy.json or policy_manifest is mandatory on workspace disk",
            )
        )
    else:
        # VAC02: Policy must be precommitted and locked
        is_locked = (policy_obj.get("policy_locked") is True) or (policy_obj.get("precommitted") is True)
        if not is_locked:
            issues.append(
                issue(
                    "POLICY_THRESHOLD_TAMPERING",
                    artifact="calibration-policy.json",
                    pointer="policy_locked",
                    message="POLICY_THRESHOLD_TAMPERING: calibration policy must be explicitly locked (policy_locked: true)",
                )
            )

        exp_pol_hash = policy_obj.get("policy_hash")
        if not exp_pol_hash:
            issues.append(
                issue(
                    "MISSING_FIELD",
                    artifact="calibration-policy.json",
                    pointer="policy_hash",
                    message="policy_hash is required to cryptographically bind policy thresholds",
                )
            )
        else:
            pol_body = {k: v for k, v in policy_obj.items() if k != "policy_hash"}
            act_pol_hash = canonical_hash(pol_body)
            norm_exp = str(exp_pol_hash).removeprefix("sha256:")
            norm_act = str(act_pol_hash).removeprefix("sha256:")
            if norm_exp != norm_act and exp_pol_hash != act_pol_hash:
                issues.append(
                    issue(
                        "POLICY_THRESHOLD_TAMPERING",
                        artifact="calibration-policy.json",
                        pointer="policy_hash",
                        expected=act_pol_hash,
                        actual=exp_pol_hash,
                        message="POLICY_THRESHOLD_TAMPERING: evaluation thresholds or case commitments modified ex-post",
                    )
                )

        # VAC10: Threshold tamper and precommitment checks
        precommit_hash = manifest.get("precommitted_policy_hash") or policy_obj.get("precommitted_policy_hash")
        if precommit_hash and exp_pol_hash:
            norm_pre = str(precommit_hash).removeprefix("sha256:")
            norm_curr = str(exp_pol_hash).removeprefix("sha256:")
            if norm_pre != norm_curr:
                issues.append(
                    issue(
                        "POLICY_THRESHOLD_TAMPERING",
                        artifact="calibration-policy.json",
                        pointer="precommitted_policy_hash",
                        expected=precommit_hash,
                        actual=exp_pol_hash,
                        message="POLICY_THRESHOLD_TAMPERING: thresholds modified ex-post invalidating precommitment receipt",
                    )
                )

        policy_thresholds = policy_obj.get("thresholds")
        if isinstance(policy_thresholds, dict) and "candidate_metrics" in recomputed:
            c_mae = recomputed["candidate_metrics"].get("mae")
            max_mae = policy_thresholds.get("max_mae")
            if c_mae is not None and max_mae is not None and not isinstance(max_mae, bool) and isinstance(max_mae, (int, float)):
                if float(c_mae) > float(max_mae):
                    issues.append(
                        issue(
                            "POLICY_THRESHOLD_TAMPERING",
                            artifact="calibration-policy.json",
                            pointer="thresholds.max_mae",
                            expected=f"<= {max_mae}",
                            actual=c_mae,
                            message=f"recomputed candidate MAE ({c_mae}) exceeds policy threshold ({max_mae})",
                        )
                    )
                    recomputed_beats = False

        # VAC09: Case bytes tamper rehash detection & Case Commitment ID Coverage (RV3-02)
        case_commits = policy_obj.get("case_commitments")
        if isinstance(case_commits, dict) and resolved_cases:
            resolved_cids = {str(c.get("case_id", "")) for c in resolved_cases}
            commit_cids = set(case_commits.keys())
            missing_from_policy = resolved_cids - commit_cids
            unrelated_in_policy = commit_cids - resolved_cids
            if missing_from_policy:
                for mcid in sorted(missing_from_policy):
                    issues.append(
                        issue(
                            "COMMITMENT_MISMATCH",
                            pointer=f"policy/case_commitments/{mcid}",
                            message=f"case {mcid} missing from policy case_commitments",
                        )
                    )
            if unrelated_in_policy:
                for ucid in sorted(unrelated_in_policy):
                    issues.append(
                        issue(
                            "COMMITMENT_MISMATCH",
                            pointer=f"policy/case_commitments/{ucid}",
                            message=f"policy commitment {ucid} does not match any hindcast case",
                        )
                    )

        for c in resolved_cases:
            cid = str(c.get("case_id", ""))
            c_clean = {k: v for k, v in c.items() if k not in ("commitment_hash", "_file_path")}
            recomputed_case_hash = canonical_hash(c_clean)
            declared_c_hash = c.get("commitment_hash")
            if declared_c_hash is not None and declared_c_hash != recomputed_case_hash:
                issues.append(
                    issue(
                        "STALE_ARTIFACT",
                        pointer=f"cases/{cid}/commitment_hash",
                        expected=recomputed_case_hash,
                        actual=declared_c_hash,
                        message="case bytes modified; declared commitment_hash does not match recomputed case hash",
                    )
                )
            if isinstance(case_commits, dict) and cid in case_commits:
                exp_c_hash = case_commits[cid]
                if recomputed_case_hash != exp_c_hash:
                    issues.append(
                        issue(
                            "STALE_ARTIFACT",
                            pointer=f"policy/case_commitments/{cid}",
                            expected=exp_c_hash,
                            actual=recomputed_case_hash,
                            message="case prediction/outcome modified after commitment hash was signed; receipts invalidated",
                        )
                    )

    # RV3-02: Evidence validation: each case must have non-empty genuine evidence
    for c in resolved_cases:
        cid = str(c.get("case_id", ""))
        c_ev = c.get("evidence")
        if not isinstance(c_ev, list) or len(c_ev) == 0:
            issues.append(
                issue(
                    "MISSING_ARTIFACT",
                    pointer=f"cases/{cid}/evidence",
                    message=f"case {cid} missing evidence records",
                )
            )
        else:
            for e_idx, ev_item in enumerate(c_ev):
                if not isinstance(ev_item, dict) or not ev_item:
                    issues.append(
                        issue(
                            "EMPTY_EVIDENCE",
                            pointer=f"cases/{cid}/evidence/{e_idx}",
                            message=f"case {cid} contains empty evidence dictionary",
                        )
                    )
                else:
                    has_substance = bool(
                        ev_item.get("id")
                        or ev_item.get("url")
                        or ev_item.get("source_url")
                        or ev_item.get("source")
                        or ev_item.get("file_path")
                        or ev_item.get("digest")
                        or ev_item.get("sha256")
                        or (ev_item.get("value") is not None and ev_item.get("publication_date"))
                    )
                    if not has_substance:
                        issues.append(
                            issue(
                                "EMPTY_EVIDENCE",
                                pointer=f"cases/{cid}/evidence/{e_idx}",
                                message=f"case {cid} evidence item lacks identifying provenance fields",
                            )
                        )

    lineage = verify_lineage(workspace, resolved_cases, policy_obj or {}, calibration_data, issues)

    # Model and Formula per-case Binding (A12, RV3-03)
    is_rolling_model = (
        calibration_data.get("model_mode") == "rolling"
        or calibration_data.get("rolling_model") is True
        or manifest.get("model_mode") == "rolling"
    )
    for c in resolved_cases:
        cid = str(c.get("case_id", ""))
        c_m_hash = c.get("model_hash")
        if c_m_hash and model_digest and c_m_hash != model_digest:
            if not is_rolling_model or not lineage["execution_verified"]:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        pointer=f"cases/{cid}/model_hash",
                        expected=model_digest,
                        actual=c_m_hash,
                        message="case prediction references mismatched model_hash",
                    )
                )
        c_f_ver = c.get("formula_version")
        if c_f_ver and c_f_ver != model_formula_version:
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    pointer=f"cases/{cid}/formula_version",
                    expected=model_formula_version,
                    actual=c_f_ver,
                    message="case prediction references mismatched formula_version",
                )
            )

    # Synthetic Fixtures / Experimental Pack Guard (A15, VAC18)
    is_synthetic = False
    if isinstance(snapshots, list):
        if any(s.get("is_synthetic") or s.get("provenance") == "synthetic" for s in snapshots if isinstance(s, dict)):
            is_synthetic = True
    for c in resolved_cases:
        if c.get("is_synthetic") or c.get("provenance") == "synthetic":
            is_synthetic = True
    if calibration_data.get("provenance") == "synthetic" or calibration_data.get("is_synthetic"):
        is_synthetic = True
    pack_manifest_path = workspace / "pack-manifest.json"
    if pack_manifest_path.is_file():
        p_man, _ = load_json_secure(pack_manifest_path)
        if isinstance(p_man, dict):
            if p_man.get("maturity") == "experimental" or p_man.get("calibration_cases", 0) == 0:
                is_synthetic = True
    if is_synthetic:
        issues.append(
            issue(
                "PACK_MATURITY",
                pointer="provenance",
                message="synthetic fixtures or experimental pack cannot elevate maturity tier to calibrated empirical status",
                severity="warning",
            )
        )

    # VAC22 / CR04 / RV2-02 / RV3-02: Error propagation & strict provenance: ANY error on calibration artifacts/policies blocks cal_verified
    has_any_error = any(i.severity == "error" for i in issues)

    # Dataset provenance check: bundle requires verified dataset_snapshots; summary requires dataset_snapshots OR verified case evidence
    has_case_evidence = (
        len(resolved_cases) >= 30
        and not any(i.code in ("EMPTY_EVIDENCE", "MISSING_ARTIFACT") and "evidence" in i.pointer for i in issues)
    )
    snapshots_ok = (
        (isinstance(snapshots, list) and len(snapshots) > 0 and not any(i.pointer.startswith("dataset_snapshots") for i in issues))
        or (not is_bundle and has_case_evidence)
    )

    # Policy precommitment check: policy must be locked and precommitted with case commitments covering all cases
    policy_dict = policy_obj if isinstance(policy_obj, dict) else {}
    case_commitments_dict = policy_dict.get("case_commitments")
    case_commitments_ok = (
        isinstance(case_commitments_dict, dict)
        and len(case_commitments_dict) >= 30
        and not any(i.code == "COMMITMENT_MISMATCH" for i in issues)
    )
    policy_precommitted = (
        (policy_dict.get("policy_locked") is True or policy_dict.get("precommitted") is True)
        and (case_commitments_ok or (is_bundle and not any(i.code == "COMMITMENT_MISMATCH" for i in issues)))
    )


    cases_provenance_ok = (
        len(resolved_cases) >= 30
        and all(c.get("forecast_origin") and c.get("official_release_date") for c in resolved_cases)
    )

    if not snapshots_ok and manifest.get("likelihood_mode") == "calibrated_probability":
        issues.append(issue("MISSING_ARTIFACT", artifact=artifact_name, pointer="dataset_snapshots", message="dataset_snapshots or case evidence required for calibrated probability mode"))
        has_any_error = True

    if not policy_precommitted and manifest.get("likelihood_mode") == "calibrated_probability":
        issues.append(issue("UNVERIFIED_PRECOMMITMENT", artifact="calibration_policy", pointer="precommitted", message="policy precommitment and case commitments required for calibrated probability mode"))
        has_any_error = True

    probability_scope = calibration_data.get("calibration_scope")
    probability_cases = bool(resolved_cases) and all(
        isinstance(c.get("point_prediction"), (int, float))
        and not isinstance(c.get("point_prediction"), bool)
        and 0 <= c["point_prediction"] <= 1
        and c.get("actual_value") in (0, 1)
        and not isinstance(c.get("actual_value"), bool)
        for c in resolved_cases
    )
    probability_verified = False
    calibration_error = None
    if probability_cases and isinstance(probability_scope, str) and probability_scope and probability_scope == policy_dict.get("calibration_scope"):
        # Fixed ten-bin reliability diagnostic, with thresholds committed in policy.
        bins: list[list[dict[str, Any]]] = [[] for _ in range(10)]
        for c in resolved_cases:
            bins[min(9, int(c["point_prediction"] * 10))].append(c)
        calibration_error = sum(
            abs(sum(c["point_prediction"] - c["actual_value"] for c in bucket))
            for bucket in bins
        ) / len(resolved_cases)
        max_ece = policy_dict.get("thresholds", {}).get("max_expected_calibration_error")
        probability_verified = (
            isinstance(max_ece, (int, float)) and not isinstance(max_ece, bool)
            and math.isfinite(max_ece) and 0 < max_ece <= 0.1
            and calibration_error <= max_ece
            and lineage["execution_verified"] and lineage["historical_provenance_verified"]
        )
    if not probability_verified and manifest.get("likelihood_mode") == "calibrated_probability":
        issues.append(issue("UNVERIFIED_PROBABILITY_CALIBRATION", artifact=artifact_name,
                            message="probability mode requires replayed binary forecasts, scoped reliability diagnostics and external holdout/vintage receipts"))
        has_any_error = True

    cal_verified = (
        probability_verified
        and not has_any_error
        and raw_case_count >= 30
        and unique_case_count >= 30
        and not has_inflation
        and not has_malformed
        and recomputed_beats
        and not is_synthetic
        and snapshots_ok
        and policy_precommitted
        and cases_provenance_ok
    )


    # Determine bundle assurance status
    if cal_verified:
        bundle_assurance_status = "calibrated"
    elif is_synthetic:
        bundle_assurance_status = "synthetic_experimental"
    elif raw_case_count < 30:
        bundle_assurance_status = "insufficient_cases"
    elif not recomputed_beats or (lineage["execution_verified"] and not has_any_error):
        bundle_assurance_status = "uncalibrated"
    else:
        bundle_assurance_status = "failed_verification"

    # Status check
    if manifest.get("likelihood_mode") == "calibrated_probability":
        if not cal_verified:
            issues.append(issue("PACK_MATURITY", artifact=artifact_name, message="calibration gates did not pass"))
    elif calibration_data.get("status") == "pass" and calibration_data.get("beats_baseline") is True and not recomputed_beats:
        issues.append(issue("REPLAY_MISMATCH", artifact=artifact_name, pointer="beats_baseline", message="calibration summary falsely claims beats_baseline"))

    attestation_type = lineage["attestation_type"]
    if calibration_data.get("hmac_signature") and attestation_type == "unattested":
        # Candidate-owned signatures are not a host trust anchor.
        issues.append(issue("UNVERIFIED_ATTESTATION", pointer="hmac_signature",
                            message="signature declaration is not an independently verified receipt", severity="warning"))

    return {
        "calibration_present": True,
        "lineage": lineage,
        "execution_verified": lineage["execution_verified"],
        "probability_calibration_verified": cal_verified,
        "expected_calibration_error": calibration_error,
        "calibration_scope": probability_scope if cal_verified else None,
        "causal_validity": "not_established",
        "calibration_verified": cal_verified,
        "beats_baseline": recomputed_beats,
        "is_synthetic": is_synthetic,
        "recomputed_metrics": recomputed,
        "attestation_type": attestation_type,
        "case_count": raw_case_count,
        "unique_case_count": unique_case_count,
        "assurance_status": bundle_assurance_status,
    }


def validate_numerical_artifacts(workspace: Path, manifest: dict[str, Any]) -> CheckResult:
    """Validate declared immutable model/run/replay/sensitivity contracts."""
    issues: list[Issue] = []
    raw_paths = manifest.get("artifact_paths")
    paths: dict[str, Any] = raw_paths if isinstance(raw_paths, dict) else {}
    manifest_simulation_mode = manifest.get("simulation_mode")
    numerical_required = isinstance(manifest_simulation_mode, str) and manifest_simulation_mode in {
        "deterministic",
        "monte_carlo",
    }
    core_artifacts = ("computational_model", "run_ledger", "replay_report")
    declared_core = {key for key in core_artifacts if nonempty_str(paths.get(key))}
    if numerical_required or declared_core:
        for key in core_artifacts:
            if key not in declared_core:
                issues.append(
                    issue(
                        "MISSING_ARTIFACT",
                        pointer=f"manifest.artifact_paths.{key}",
                        message="numerical modes require model, run, and replay contracts",
                    )
                )

    def load_declared(key: str) -> dict[str, Any] | None:
        relative = paths.get(key)
        if relative is None:
            return None
        _, data, load_issues = load_workspace_artifact(workspace, str(relative), kind="json")
        issues.extend(load_issues)
        if not isinstance(data, dict):
            if not load_issues:
                issues.append(issue("TYPE", artifact=str(relative), message="top-level must be object"))
            return None
        return data

    model = load_declared("computational_model")
    run = load_declared("run_ledger")
    replay = load_declared("replay_report")
    sensitivity = load_declared("sensitivity_report")
    calibration_report = load_declared("calibration_report")
    calibration_bundle = load_declared("calibration_bundle")
    model_digest: str | None = None
    model_formula_version = LEGACY_FORMULA_VERSION
    independent_replay_passed = False
    independent_result_hash: str | None = None
    independent_result: dict[str, Any] | None = None
    independent_model: ComputationalModel | None = None
    independent_config: EngineConfig | None = None
    if model is not None:
        reject_unknown_fields(
            model,
            frozenset(
                {
                    "schema_version",
                    "model_version",
                    "formula_version",
                    "model_hash",
                    "variables",
                    "edges",
                    "interventions",
                    "stochastic_shocks",
                    "source_hashes",
                    "source_set_hash",
                }
            ),
            "computational_model",
            issues,
        )
        for field in ("schema_version", "model_version", "model_hash", "variables", "edges", "interventions", "source_hashes", "source_set_hash"):
            if field not in model:
                issues.append(issue("MISSING_FIELD", artifact="computational_model", pointer=field, message="required"))
        model_body = {key: model.get(key) for key in ("variables", "edges", "interventions")}
        if model.get("stochastic_shocks"):
            model_body["stochastic_shocks"] = model.get("stochastic_shocks")
        model_formula_version = str(model.get("formula_version", LEGACY_FORMULA_VERSION))
        if model_formula_version not in SUPPORTED_FORMULA_VERSIONS:
            issues.append(issue("SCHEMA", artifact="computational_model", pointer="formula_version", actual=model_formula_version))
            model_formula_version = FORMULA_VERSION
        model_digest = canonical_hash(model_body)
        if model.get("model_hash") != model_digest:
            issues.append(issue("REPLAY_MISMATCH", artifact="computational_model", pointer="model_hash", expected=model_digest, actual=model.get("model_hash")))
        source_hashes = model.get("source_hashes")
        if not isinstance(source_hashes, dict):
            issues.append(issue("TYPE", artifact="computational_model", pointer="source_hashes", message="must be object"))
        else:
            if model.get("source_set_hash") != canonical_hash(source_hashes):
                issues.append(issue("REPLAY_MISMATCH", artifact="computational_model", pointer="source_set_hash", message="source set digest mismatch"))
            for relative, expected in source_hashes.items():
                path, path_issues = resolve_in_workspace(workspace, str(relative), must_exist=True, require_file=True)
                issues.extend(path_issues)
                if path is None:
                    continue
                if relative.replace("\\", "/") == "simulation-manifest.json":
                    contract_digest = canonical_hash(manifest_model_contract_payload(manifest))
                    legacy_digest = canonical_hash(manifest_integrity_payload(manifest))
                    if expected not in {contract_digest, legacy_digest}:
                        issues.append(
                            issue(
                                "STALE_ARTIFACT",
                                artifact=str(relative),
                                message="compiled model source changed",
                                expected=expected,
                                actual=contract_digest,
                            )
                        )
                else:
                    actual = artifact_integrity_hash(path, str(relative), manifest)
                    if actual != expected:
                        issues.append(issue("STALE_ARTIFACT", artifact=str(relative), message="compiled model source changed", expected=expected, actual=actual))

    if run is not None:
        reject_unknown_fields(
            run,
            frozenset(
                {
                    "schema_version",
                    "run_contract_version",
                    "formula_version",
                    "mode",
                    "ticks",
                    "model_hash",
                    "config",
                    "config_hash",
                    "result_hash",
                    "result",
                    "trace_contract",
                    "trace_execution_binding",
                    "warnings",
                    "contract_hash",
                }
            ),
            "run_ledger",
            issues,
        )
        for field in (
            "schema_version",
            "run_contract_version",
            "mode",
            "ticks",
            "model_hash",
            "config",
            "config_hash",
            "result_hash",
            "result",
            "trace_contract",
            "trace_execution_binding",
            "contract_hash",
        ):
            if field not in run:
                issues.append(issue("MISSING_FIELD", artifact="run_ledger", pointer=field, message="required"))
        if run.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
            issues.append(
                issue(
                    "SCHEMA",
                    artifact="run_ledger",
                    pointer="schema_version",
                    expected=list(SUPPORTED_SCHEMA_VERSIONS),
                    actual=run.get("schema_version"),
                )
            )
        run_contract_version = run.get("run_contract_version")
        if run_contract_version not in {"aleph-run-2.0", "aleph-run-2.1", "aleph-run-2.2"}:
            issues.append(issue("SCHEMA", artifact="run_ledger", pointer="run_contract_version", actual=run_contract_version))
        expected_run_formula = (
            LEGACY_FORMULA_VERSION
            if run_contract_version == "aleph-run-2.0"
            else FORMULA_VERSION
            if run_contract_version == "aleph-run-2.1"
            else FORMULA_VERSION_2_2 if run_contract_version == "aleph-run-2.2" else None
        )
        expected_binding_version = (
            BINDING_V1
            if run_contract_version == "aleph-run-2.0"
            else BINDING_V2
            if run_contract_version == "aleph-run-2.1"
            else BINDING_V3 if run_contract_version == "aleph-run-2.2" else None
        )
        run_formula_version = run.get("formula_version", LEGACY_FORMULA_VERSION)
        if run_formula_version not in SUPPORTED_FORMULA_VERSIONS:
            issues.append(issue("SCHEMA", artifact="run_ledger", pointer="formula_version", actual=run_formula_version))
            run_formula_version = FORMULA_VERSION
        if run.get("run_contract_version") in {"aleph-run-2.1", "aleph-run-2.2"} and "formula_version" not in run:
            issues.append(issue("MISSING_FIELD", artifact="run_ledger", pointer="formula_version", message=f"required for {run_contract_version}"))
        if expected_run_formula is not None and run_formula_version != expected_run_formula:
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    artifact="run_ledger",
                    pointer="formula_version",
                    message="run contract and formula versions are incompatible",
                    expected=expected_run_formula,
                    actual=run_formula_version,
                )
            )
        manifest_formula_version = manifest.get("formula_version")
        if (
            manifest_formula_version in SUPPORTED_FORMULA_VERSIONS
            and run_formula_version != manifest_formula_version
        ):
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    artifact="run_ledger",
                    pointer="formula_version",
                    message="run formula version differs from the simulation manifest",
                    expected=manifest_formula_version,
                    actual=run_formula_version,
                )
            )
        if model is not None and str(run_formula_version) != model_formula_version:
            issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="formula_version", expected=model_formula_version, actual=run_formula_version))
        run_mode = run.get("mode")
        if not isinstance(run_mode, str) or run_mode not in {"deterministic", "monte_carlo"}:
            issues.append(issue("ENUM", artifact="run_ledger", pointer="mode", actual=run.get("mode")))
        if run.get("mode") != manifest.get("simulation_mode"):
            issues.append(
                issue(
                    "TRACK_MISMATCH",
                    artifact="run_ledger",
                    pointer="mode",
                    expected=manifest.get("simulation_mode"),
                    actual=run.get("mode"),
                    message="manifest and numerical run modes must match",
                )
            )
        ticks = run.get("ticks")
        if not isinstance(ticks, int) or isinstance(ticks, bool) or ticks < 0:
            issues.append(
                issue(
                    "TYPE",
                    artifact="run_ledger",
                    pointer="ticks",
                    message="must be a non-negative integer",
                )
            )
        for field in ("model_hash", "config_hash", "result_hash", "contract_hash"):
            digest = run.get(field)
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                issues.append(
                    issue(
                        "SCHEMA",
                        artifact="run_ledger",
                        pointer=field,
                        message="must be SHA-256",
                    )
                )
        contract_body = {key: value for key, value in run.items() if key != "contract_hash"}
        if run.get("contract_hash") != canonical_hash(contract_body):
            issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="contract_hash", message="run contract hash mismatch"))
        config = run.get("config")
        if not isinstance(config, dict) or run.get("config_hash") != canonical_hash(config if isinstance(config, dict) else {}):
            issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="config_hash", message="config hash mismatch"))
        if model_digest is not None and run.get("model_hash") != model_digest:
            issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="model_hash", message="run/model hash mismatch", expected=model_digest, actual=run.get("model_hash")))
        result = run.get("result")
        if not isinstance(result, dict):
            issues.append(issue("TYPE", artifact="run_ledger", pointer="result", message="must be object"))
        else:
            recorded_result_hash = result.get("run_hash")
            if run.get("mode") == "monte_carlo":
                summary = result.get("summary")
                recorded_result_hash = summary.get("canonical_hash") if isinstance(summary, dict) else None
            if run.get("result_hash") != recorded_result_hash:
                issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="result_hash", message="result hash does not bind result", expected=recorded_result_hash, actual=run.get("result_hash")))
        if model is not None and isinstance(config, dict) and isinstance(ticks, int) and not isinstance(ticks, bool):
            try:
                raw_variables = model.get("variables")
                raw_edges = model.get("edges")
                raw_interventions = model.get("interventions")
                if not isinstance(raw_variables, dict) or not isinstance(raw_edges, list) or not isinstance(raw_interventions, list):
                    raise ValueError("compiled model payload is incomplete")
                replay_model = model_from_dict(
                    model,
                    formula_version=str(run_formula_version),
                )
                replay_config = EngineConfig(**config)
                if replay_config.mode != run.get("mode"):
                    raise ValueError("run mode does not match hashed engine configuration")
                independent_model = replay_model
                independent_config = replay_config
                independent_result = (
                    run_monte_carlo(replay_model, replay_config, ticks=ticks)
                    if run.get("mode") == "monte_carlo"
                    else run_deterministic(replay_model, replay_config, ticks=ticks, run_id=0)
                )
                independent_result_hash = (
                    (independent_result.get("summary") or {}).get("canonical_hash")
                    if run.get("mode") == "monte_carlo"
                    else independent_result.get("run_hash")
                )
                independent_replay_passed = bool(
                    independent_result.get("ok")
                    and independent_result_hash == run.get("result_hash")
                    and semantic_result_payload(independent_result)
                    == semantic_result_payload(cast(dict[str, Any], result))
                )
                if not independent_replay_passed:
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact="run_ledger",
                            pointer="result",
                            expected=independent_result_hash,
                            actual=run.get("result_hash"),
                            message="validator-independent engine replay differs from the saved result",
                        )
                    )
                for health_item in inspect_execution_health(
                    replay_model,
                    replay_config,
                    ticks=ticks,
                    run_id=0,
                    result=independent_result if run.get("mode") != "monte_carlo" else None,
                ):
                    issues.append(
                        issue(
                            str(health_item.get("code", "EXECUTION_HEALTH")),
                            severity="warning",
                            artifact="run_ledger",
                            pointer=str(health_item.get("pointer", "result")),
                            message=str(health_item.get("message", "execution health warning")),
                            expected=health_item.get("expected"),
                            actual=health_item.get("actual"),
                        )
                    )
            except (TypeError, ValueError) as exc:
                issues.append(
                    issue(
                        "REPLAY_MISMATCH",
                        artifact="run_ledger",
                        pointer="config",
                        message=f"independent engine replay failed: {exc}",
                    )
                )
        trace_rows_for_binding: list[dict[str, Any]] | None = None
        trace_data_for_binding: dict[str, Any] | None = None
        bound_trace_hash: str | None = None
        trace_contract = run.get("trace_contract")
        if not isinstance(trace_contract, dict):
            issues.append(
                issue(
                    "TYPE",
                    artifact="run_ledger",
                    pointer="trace_contract",
                    message="must be an object binding the propagation trace",
                )
            )
        else:
            reject_unknown_fields(
                trace_contract,
                frozenset({"path", "sha256", "row_count", "replay_hash"}),
                "run_ledger.trace_contract",
                issues,
            )
            for field in ("path", "sha256", "row_count"):
                if field not in trace_contract:
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            artifact="run_ledger",
                            pointer=f"trace_contract.{field}",
                            message="required",
                        )
                    )
            trace_relative = trace_contract.get("path")
            declared_trace = paths.get("execution_trace") or paths.get("propagation_trace")
            if not nonempty_str(trace_relative):
                issues.append(
                    issue(
                        "TYPE",
                        artifact="run_ledger",
                        pointer="trace_contract.path",
                        message="must be a workspace-relative string",
                    )
                )
            elif declared_trace is not None and str(trace_relative).replace("\\", "/") != str(
                declared_trace
            ).replace("\\", "/"):
                issues.append(
                    issue(
                        "REPLAY_MISMATCH",
                        artifact="run_ledger",
                        pointer="trace_contract.path",
                        expected=declared_trace,
                        actual=trace_relative,
                        message="run contract must bind the declared propagation trace",
                    )
                )
            trace_hash = trace_contract.get("sha256")
            if not isinstance(trace_hash, str) or re.fullmatch(r"[0-9a-f]{64}", trace_hash) is None:
                issues.append(
                    issue(
                        "SCHEMA",
                        artifact="run_ledger",
                        pointer="trace_contract.sha256",
                        message="must be SHA-256",
                    )
                )
            else:
                bound_trace_hash = trace_hash
            row_count = trace_contract.get("row_count")
            is_json_trace = isinstance(trace_relative, str) and trace_relative.endswith(".json")
            min_rows = 0 if is_json_trace else 1
            if not isinstance(row_count, int) or isinstance(row_count, bool) or row_count < min_rows:
                issues.append(
                    issue(
                        "TYPE",
                        artifact="run_ledger",
                        pointer="trace_contract.row_count",
                        message="must be a non-negative integer" if is_json_trace else "must be a positive integer",
                    )
                )
            if nonempty_str(trace_relative):
                trace_path, trace_path_issues = resolve_in_workspace(
                    workspace,
                    str(trace_relative),
                    must_exist=True,
                    require_file=True,
                )
                issues.extend(trace_path_issues)
                if trace_path is not None:
                    current_trace_hash = sha256_file(trace_path)
                    if trace_hash != current_trace_hash:
                        issues.append(
                            issue(
                                "REPLAY_MISMATCH",
                                artifact=str(trace_relative),
                                pointer="trace_contract.sha256",
                                expected=trace_hash,
                                actual=current_trace_hash,
                                message="propagation trace digest changed",
                            )
                        )
                    if str(trace_relative).endswith(".json"):
                        _, trace_doc, trace_load_issues = load_workspace_artifact(
                            workspace, str(trace_relative), kind="json"
                        )
                        issues.extend(trace_load_issues)
                        if isinstance(trace_doc, dict):
                            trace_data_for_binding = trace_doc
                            steps = trace_doc.get("steps")
                            trace_rows = steps if isinstance(steps, list) else []
                            trace_formula = trace_doc.get("formula_version")
                            if trace_formula is not None and trace_formula != run_formula_version:
                                issues.append(
                                    issue(
                                        "TRACK_MISMATCH",
                                        artifact=str(trace_relative),
                                        pointer="formula_version",
                                        message="trace formula version differs from the numerical run",
                                        expected=run_formula_version,
                                        actual=[trace_formula],
                                    )
                                )
                        else:
                            trace_rows = []
                    else:
                        _, raw_trace_rows, trace_load_issues = load_workspace_artifact(
                            workspace, str(trace_relative), kind="jsonl"
                        )
                        issues.extend(trace_load_issues)
                        trace_rows = raw_trace_rows if isinstance(raw_trace_rows, list) else []
                    if isinstance(trace_rows, list) and row_count != len(trace_rows):
                        issues.append(
                            issue(
                                "REPLAY_MISMATCH",
                                artifact=str(trace_relative),
                                pointer="trace_contract.row_count",
                                expected=row_count,
                                actual=len(trace_rows),
                                message="propagation trace row count changed",
                            )
                        )
                    if isinstance(trace_rows, list) and all(isinstance(row, dict) for row in trace_rows):
                        trace_rows_for_binding = cast(list[dict[str, Any]], trace_rows)
                        if not str(trace_relative).endswith(".json"):
                            trace_formula_versions = {
                                row.get("formula_version") for row in trace_rows_for_binding
                            }
                            if trace_formula_versions != {run_formula_version}:
                                issues.append(
                                    issue(
                                        "TRACK_MISMATCH",
                                        artifact=str(trace_relative),
                                        pointer="formula_version",
                                        message="trace formula version differs from the numerical run",
                                        expected=run_formula_version,
                                        actual=sorted(str(value) for value in trace_formula_versions),
                                    )
                                )

        execution_binding = run.get("trace_execution_binding")
        if not isinstance(execution_binding, dict):
            issues.append(
                issue(
                    "TYPE",
                    artifact="run_ledger",
                    pointer="trace_execution_binding",
                    message="must bind trace rows to independently replayed engine histories",
                )
            )
        else:
            reject_unknown_fields(
                execution_binding,
                frozenset(
                    {
                        "version",
                        "mode",
                        "ticks",
                        "rows",
                        "formula_version",
                        "dynamics_hashes",
                        "resolved_parameters_hash",
                        "binding_hash",
                    }
                ),
                "run_ledger.trace_execution_binding",
                issues,
            )
            for field in ("version", "mode", "ticks", "rows", "binding_hash"):
                if field not in execution_binding:
                    issues.append(
                        issue(
                            "MISSING_FIELD",
                            artifact="run_ledger",
                            pointer=f"trace_execution_binding.{field}",
                            message="required",
                        )
                    )
            binding_body = {
                key: value for key, value in execution_binding.items() if key != "binding_hash"
            }
            if execution_binding.get("binding_hash") != canonical_hash(binding_body):
                issues.append(
                    issue(
                        "REPLAY_MISMATCH",
                        artifact="run_ledger",
                        pointer="trace_execution_binding.binding_hash",
                        message="trace execution binding hash mismatch",
                    )
                )
            binding_version = execution_binding.get("version")
            if (
                binding_version not in {BINDING_V1, BINDING_V2, BINDING_V3}
                or execution_binding.get("mode") != run.get("mode")
                or execution_binding.get("ticks") != run.get("ticks")
            ):
                issues.append(
                    issue(
                        "REPLAY_MISMATCH",
                        artifact="run_ledger",
                        pointer="trace_execution_binding",
                        message="trace execution binding header differs from run contract",
                    )
                )
            if expected_binding_version is not None and binding_version != expected_binding_version:
                issues.append(
                    issue(
                        "TRACK_MISMATCH",
                        artifact="run_ledger",
                        pointer="trace_execution_binding.version",
                        message="execution binding version is incompatible with the run contract",
                        expected=expected_binding_version,
                        actual=binding_version,
                    )
                )
            if binding_version in {BINDING_V2, BINDING_V3}:
                for field in ("formula_version", "dynamics_hashes", "resolved_parameters_hash"):
                    if field not in execution_binding:
                        issues.append(issue("MISSING_FIELD", artifact="run_ledger", pointer=f"trace_execution_binding.{field}", message=f"required for {binding_version}"))
                if execution_binding.get("formula_version") != run_formula_version:
                    issues.append(issue("REPLAY_MISMATCH", artifact="run_ledger", pointer="trace_execution_binding.formula_version", expected=run_formula_version, actual=execution_binding.get("formula_version")))
            if (
                independent_model is not None
                and independent_config is not None
                and independent_result is not None
                and trace_rows_for_binding is not None
                and isinstance(ticks, int)
                and not isinstance(ticks, bool)
            ):
                expected_binding, binding_issues = build_trace_execution_binding(
                    trace_data_for_binding if trace_data_for_binding is not None else trace_rows_for_binding,
                    independent_model,
                    independent_config,
                    ticks=ticks,
                    result=independent_result,
                    manifest=manifest,
                    binding_version=str(binding_version) if isinstance(binding_version, str) else None,
                )
                issues.extend(binding_issues)
                if expected_binding != execution_binding:
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact="run_ledger",
                            pointer="trace_execution_binding",
                            expected=expected_binding,
                            actual=execution_binding,
                            message="saved trace execution binding differs from independent engine replay",
                        )
                    )

        branch_relative = paths.get("branch_ledger", "branch-ledger.json")
        _, numerical_branch_ledger, branch_load_issues = load_workspace_artifact(
            workspace,
            str(branch_relative),
            kind="json",
        )
        issues.extend(branch_load_issues)
        if isinstance(numerical_branch_ledger, dict):
            raw_numerical_branches = numerical_branch_ledger.get("branches")
            if isinstance(raw_numerical_branches, list):
                numerical_branches = [
                    value for value in raw_numerical_branches if isinstance(value, dict)
                ]
                derivations = {value.get("derivation") for value in numerical_branches}
                if len(derivations) != 1:
                    issues.append(
                        issue(
                            "TRACK_MISMATCH",
                            artifact=str(branch_relative),
                            pointer="branches",
                            message="a numerical branch ledger cannot mix analyst-authored and engine-derived branches",
                            actual=sorted(str(value) for value in derivations),
                        )
                    )
                for index, branch in enumerate(numerical_branches):
                    if branch.get("trace_hash") != bound_trace_hash:
                        issues.append(
                            issue(
                                "REPLAY_MISMATCH",
                                artifact=str(branch_relative),
                                pointer=f"branches/{index}/trace_hash",
                                expected=bound_trace_hash,
                                actual=branch.get("trace_hash"),
                                message="branch must bind the run contract propagation trace",
                            )
                        )
                if derivations == {"analyst_authored"}:
                    for index, branch in enumerate(numerical_branches):
                        for field in ("representative_run", "engine_cluster_id", "member_count"):
                            if branch.get(field) is not None:
                                issues.append(
                                    issue(
                                        "TRACK_MISMATCH",
                                        artifact=str(branch_relative),
                                        pointer=f"branches/{index}/{field}",
                                        message="analyst-authored branches cannot claim engine-derived metadata",
                                    )
                                )
                elif derivations == {"engine_derived"}:
                    if run.get("mode") == "deterministic":
                        if len(numerical_branches) != 1:
                            issues.append(
                                issue(
                                    "BRANCH_COUNT",
                                    artifact=str(branch_relative),
                                    message="a deterministic engine run yields exactly one engine-derived branch",
                                    actual=len(numerical_branches),
                                )
                            )
                        for index, branch in enumerate(numerical_branches):
                            if branch.get("representative_run") != "run:0" or branch.get("relative_weight") != 1.0:
                                issues.append(
                                    issue(
                                        "REPLAY_MISMATCH",
                                        artifact=str(branch_relative),
                                        pointer=f"branches/{index}",
                                        message="deterministic engine branch must bind run:0 with weight 1.0",
                                    )
                                )
                    else:
                        summary = result.get("summary") if isinstance(result, dict) else None
                        raw_clusters = summary.get("branches") if isinstance(summary, dict) else None
                        clusters = {
                            str(value.get("id")): value
                            for value in raw_clusters
                            if isinstance(value, dict) and nonempty_str(value.get("id"))
                        } if isinstance(raw_clusters, list) else {}
                        declared_clusters = {
                            str(value.get("engine_cluster_id")) for value in numerical_branches
                        }
                        if declared_clusters != set(clusters):
                            issues.append(
                                issue(
                                    "REPLAY_MISMATCH",
                                    artifact=str(branch_relative),
                                    pointer="branches",
                                    expected=sorted(clusters),
                                    actual=sorted(declared_clusters),
                                    message="engine-derived branches must cover every Monte Carlo cluster exactly once",
                                )
                            )
                        for index, branch in enumerate(numerical_branches):
                            cluster = clusters.get(str(branch.get("engine_cluster_id")))
                            if cluster is None:
                                continue
                            expected_fields = {
                                "representative_run": cluster.get("representative_run"),
                                "member_count": cluster.get("member_count"),
                                "relative_weight": cluster.get("relative_weight"),
                            }
                            for field, expected in expected_fields.items():
                                branch_actual = branch.get(field)
                                numeric_match = (
                                    field == "relative_weight"
                                    and isinstance(branch_actual, (int, float))
                                    and not isinstance(branch_actual, bool)
                                    and isinstance(expected, (int, float))
                                    and math.isclose(float(branch_actual), float(expected), rel_tol=1e-12, abs_tol=1e-12)
                                )
                                if branch_actual != expected and not numeric_match:
                                    issues.append(
                                        issue(
                                            "REPLAY_MISMATCH",
                                            artifact=str(branch_relative),
                                            pointer=f"branches/{index}/{field}",
                                            expected=expected,
                                            actual=branch_actual,
                                            message="branch metadata differs from Monte Carlo cluster",
                                        )
                                    )

    if replay is not None:
        replay_fields = frozenset(
            {
                "schema_version",
                "formula_version",
                "recorded_contract_hash",
                "contract_hash_ok",
                "recorded_model_hash",
                "current_model_hash",
                "model_hash_ok",
                "config_hash_ok",
                "recorded_result_hash",
                "replay_result_hash",
                "result_hash_ok",
                "saved_result_ok",
                "trace_rows",
                "trace_contract_ok",
                "trace_execution_binding_ok",
                "recorded_trace_hash",
                "current_trace_hash",
                "trace_ok",
                "issues",
                "match",
                "report_hash",
            }
        )
        reject_unknown_fields(replay, replay_fields, "replay_report", issues)
        for field in replay_fields:
            if field not in replay:
                issues.append(issue("MISSING_FIELD", artifact="replay_report", pointer=field, message="required"))
        replay_body = {key: value for key, value in replay.items() if key != "report_hash"}
        if replay.get("report_hash") != canonical_hash(replay_body):
            issues.append(issue("REPLAY_MISMATCH", artifact="replay_report", pointer="report_hash", message="replay report hash mismatch"))
        expected_replay_formula = (
            run.get("formula_version", LEGACY_FORMULA_VERSION)
            if isinstance(run, dict)
            else FORMULA_VERSION
        )
        if replay.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS or replay.get("formula_version") != expected_replay_formula:
            issues.append(issue("SCHEMA", artifact="replay_report", message="replay schema/formula version mismatch"))
        required_flags = (
            "contract_hash_ok",
            "model_hash_ok",
            "config_hash_ok",
            "result_hash_ok",
            "saved_result_ok",
            "trace_contract_ok",
            "trace_execution_binding_ok",
            "trace_ok",
            "match",
        )
        for field in required_flags:
            if replay.get(field) is not True:
                issues.append(issue("REPLAY_MISMATCH", artifact="replay_report", pointer=field, message="saved replay must match", actual=replay.get(field)))
        if run is not None and replay.get("recorded_contract_hash") != run.get("contract_hash"):
            issues.append(issue("REPLAY_MISMATCH", artifact="replay_report", pointer="recorded_contract_hash", message="replay report references different run"))
        if run is not None:
            expected_trace: dict[str, Any] = (
                cast(dict[str, Any], run.get("trace_contract"))
                if isinstance(run.get("trace_contract"), dict)
                else {}
            )
            replay_bindings = {
                "recorded_model_hash": run.get("model_hash"),
                "current_model_hash": model_digest,
                "recorded_result_hash": run.get("result_hash"),
                "replay_result_hash": independent_result_hash,
                "trace_rows": expected_trace.get("row_count"),
                "recorded_trace_hash": expected_trace.get("sha256"),
                "current_trace_hash": expected_trace.get("sha256"),
            }
            for field, expected in replay_bindings.items():
                if replay.get(field) != expected:
                    issues.append(
                        issue(
                            "REPLAY_MISMATCH",
                            artifact="replay_report",
                            pointer=field,
                            expected=expected,
                            actual=replay.get(field),
                            message="replay report binding differs from independent validation",
                        )
                    )
        if not independent_replay_passed:
            issues.append(issue("REPLAY_MISMATCH", artifact="replay_report", message="independent replay did not pass"))
        if replay.get("issues") != []:
            issues.append(issue("REPLAY_MISMATCH", artifact="replay_report", pointer="issues", message="successful replay must have no issues"))

    target_calibration = calibration_report if calibration_report is not None else calibration_bundle
    cal_eval: dict[str, Any] = {}
    calibration_results = []
    for target_name, target in (("calibration_report", calibration_report), ("calibration_bundle", calibration_bundle)):
        if target is not None:
            calibration_results.append(validate_calibration_artifacts(
                workspace, manifest, target, model_digest, model_formula_version, model,
                issues, artifact_name=target_name,
            ))
    if calibration_results:
        cal_eval = calibration_results[0]
        if len(calibration_results) > 1:
            for field in ("case_count", "unique_case_count", "recomputed_metrics", "assurance_status", "calibration_scope"):
                if calibration_results[0].get(field) != calibration_results[1].get(field):
                    issues.append(issue("CALIBRATION_VIEW_MISMATCH", pointer=field,
                                        message="calibration summary and bundle disagree"))
            cal_eval["calibration_verified"] = all(r.get("calibration_verified") for r in calibration_results) and not any(i.severity == "error" for i in issues)
    elif manifest.get("likelihood_mode") == "calibrated_probability":
        issues.append(issue("MISSING_ARTIFACT", pointer="manifest.artifact_paths.calibration_report",
                            message="calibrated_probability mode requires a calibration report or bundle"))

    if sensitivity is not None:
        declared_hash = sensitivity.get("report_hash")
        body = {key: value for key, value in sensitivity.items() if key != "report_hash"}
        if declared_hash != canonical_hash(body):
            issues.append(issue("REPLAY_MISMATCH", artifact="sensitivity_report", pointer="report_hash", message="sensitivity report hash mismatch"))
        if model_digest is not None and sensitivity.get("model_hash") != model_digest:
            issues.append(issue("REPLAY_MISMATCH", artifact="sensitivity_report", pointer="model_hash", message="sensitivity/model hash mismatch"))
        if sensitivity.get("formula_version") != model_formula_version:
            issues.append(
                issue(
                    "REPLAY_MISMATCH",
                    artifact="sensitivity_report",
                    pointer="formula_version",
                    message="sensitivity formula version differs from the compiled model",
                    expected=model_formula_version,
                    actual=sensitivity.get("formula_version"),
                )
            )
        if model is not None and sensitivity.get("model_version") != model.get("model_version"):
            issues.append(
                issue(
                    "REPLAY_MISMATCH",
                    artifact="sensitivity_report",
                    pointer="model_version",
                    message="sensitivity model version differs from the compiled model",
                    expected=model.get("model_version"),
                    actual=sensitivity.get("model_version"),
                )
            )
    return _check(
        "numerical_artifacts",
        issues,
        {
            "model_present": model is not None,
            "run_present": run is not None,
            "replay_present": replay is not None,
            "sensitivity_present": sensitivity is not None,
            "numerical_required": numerical_required,
            "independent_replay_passed": independent_replay_passed,
            "calibration_present": target_calibration is not None,
            "calibration_verified": cal_eval.get("calibration_verified", False),
            "execution_verified": cal_eval.get("execution_verified", False),
            "probability_calibration_verified": cal_eval.get("calibration_verified", False),
            "lineage": cal_eval.get("lineage", {}),
            "is_synthetic": cal_eval.get("is_synthetic", False),
            "recomputed_metrics": cal_eval.get("recomputed_metrics", {}),
            "beats_baseline": cal_eval.get("beats_baseline", False),
            "attestation_type": cal_eval.get("attestation_type", "unattested"),
            "assurance_status": cal_eval.get("assurance_status", "uncalibrated"),
            "case_count": cal_eval.get("case_count"),
            "unique_case_count": cal_eval.get("unique_case_count"),
        },
    )


def validate_workspace(
    workspace: Path,
    mode: str = "final",
    require_report: bool = False,
    *,
    verify_integrity: bool = True,
    require_receipts: bool = False,
) -> dict[str, Any]:
    workspace = workspace.resolve()
    all_issues: list[Issue] = []
    checks: dict[str, Any] = {}

    if not workspace.is_dir():
        return _fail_result(mode, [issue("MISSING_ARTIFACT", artifact=str(workspace), message="workspace directory missing")], checks, "workspace directory missing")
    workspace_bytes, budget_issues = validate_workspace_budget(workspace)
    checks["resources"] = _check("resources", budget_issues, {"workspace_bytes": workspace_bytes}).to_dict()
    all_issues.extend(budget_issues)
    if any(problem.severity == "error" for problem in budget_issues):
        return _fail_result(mode, all_issues, checks, "workspace resource limit failed")

    man_path, manifest, man_issues = load_workspace_artifact(workspace, "simulation-manifest.json", kind="json")
    all_issues.extend(man_issues)
    if not isinstance(manifest, dict):
        return _fail_result(mode, all_issues, checks, "missing or invalid manifest")

    c_paths = validate_paths(manifest, workspace)
    checks["paths"] = c_paths.to_dict()
    all_issues.extend(c_paths.issues)

    c_man = validate_manifest_core(manifest, mode)
    checks["manifest"] = c_man.to_dict()
    all_issues.extend(c_man.issues)

    raw_artifact_paths = manifest.get("artifact_paths")
    artifact_paths: dict[str, Any] = raw_artifact_paths if isinstance(raw_artifact_paths, dict) else {}

    def rel(key: str, default: str) -> str:
        return str(artifact_paths.get(key, default))

    # Load core artifacts upfront so workspace-wide assumption-only provenance can be assessed
    ev_path, ev_rows, ev_iss = load_workspace_artifact(workspace, rel("evidence_map", "evidence-map.csv"), kind="csv")
    all_issues.extend(ev_iss)

    _, nodes_raw, n_iss = load_workspace_artifact(workspace, rel("nodes", "nodes.json"), kind="json")
    all_issues.extend(n_iss)
    if not isinstance(nodes_raw, list):
        all_issues.append(issue("TYPE", artifact=rel("nodes", "nodes.json"), message="top-level must be array"))
        nodes: list[Any] = []
    else:
        nodes = nodes_raw

    _, edges_raw, e_iss = load_workspace_artifact(workspace, rel("edges", "edges.json"), kind="json")
    all_issues.extend(e_iss)
    if not isinstance(edges_raw, list):
        all_issues.append(issue("TYPE", artifact=rel("edges", "edges.json"), message="top-level must be array"))
        edges: list[Any] = []
    else:
        edges = edges_raw

    _, actors_raw, a_iss = load_workspace_artifact(workspace, rel("actors", "actors.json"), kind="json")
    all_issues.extend(a_iss)
    if not isinstance(actors_raw, list):
        all_issues.append(issue("TYPE", artifact=rel("actors", "actors.json"), message="top-level must be array"))
        actors: list[Any] = []
    else:
        actors = actors_raw

    _, branches_raw, b_iss = load_workspace_artifact(workspace, rel("branch_ledger", "branch-ledger.json"), kind="json")
    all_issues.extend(b_iss)

    assumption_only_proven, _assumption_only_reasons = _assess_assumption_only_workspace(
        manifest, nodes, edges, actors, branches_raw, ev_rows or []
    )

    # evidence
    c_ev, evidence_ids = validate_evidence(
        ev_rows or [],
        manifest,
        mode,
        assumption_only_proven=assumption_only_proven,
    )
    checks["evidence"] = c_ev.to_dict()
    all_issues.extend(c_ev.issues)

    timestep_days = _resolve_workspace_timestep_days(workspace, manifest)
    c_nodes, node_ids = validate_nodes(nodes, evidence_ids, manifest, timestep_days=timestep_days)
    checks["nodes"] = c_nodes.to_dict()
    all_issues.extend(c_nodes.issues)
    if manifest.get("stochastic_shocks") is not None:
        shock_ref_issues: list[Issue] = []
        _validate_stochastic_shocks_refs(manifest.get("stochastic_shocks"), node_ids, shock_ref_issues)
        if shock_ref_issues:
            all_issues.extend(shock_ref_issues)
            merged_man_issues = [*c_man.issues, *shock_ref_issues]
            checks["manifest"] = _check("manifest", merged_man_issues).to_dict()

    node_types = {str(node.get("id")): node.get("type") for node in nodes if isinstance(node, dict)}
    node_scales = {str(node.get("id")): node.get("scale", "level") for node in nodes if isinstance(node, dict)}
    nodes_by_id = {str(node.get("id")): node for node in nodes if isinstance(node, dict) and nonempty_str(node.get("id"))}
    c_edges, edge_by_id = validate_edges(
        edges,
        node_ids,
        evidence_ids,
        node_types,
        node_scales,
        nodes_by_id=nodes_by_id,
        manifest=manifest,
        mode=mode,
    )
    checks["edges"] = c_edges.to_dict()
    checks["graph"] = c_edges.to_dict()  # alias
    all_issues.extend(c_edges.issues)

    c_act, actor_ids = validate_actors(actors, node_ids, evidence_ids, nodes, manifest)
    checks["actors"] = c_act.to_dict()
    checks["human_tracks"] = c_act.to_dict()
    all_issues.extend(c_act.issues)

    c_br = validate_branches(branches_raw, set(edge_by_id), actor_ids, evidence_ids, manifest, node_ids)
    checks["branches"] = c_br.to_dict()
    all_issues.extend(c_br.issues)

    trace_doc: Any = None
    trace_rel = rel("execution_trace", "") or rel("propagation_trace", "propagation-trace.jsonl")
    if trace_rel.endswith(".json"):
        _, trace_doc, t_iss = load_workspace_artifact(workspace, trace_rel, kind="json")
        exec_trace_issues = list(t_iss)
        trace_rows = trace_doc.get("steps", []) if isinstance(trace_doc, dict) else []
        try:
            from .trace_contract import validate_execution_trace_data
            if isinstance(trace_doc, dict):
                exec_trace_issues.extend(
                    validate_execution_trace_data(trace_doc, node_ids=node_ids, edge_by_id=edge_by_id, manifest=manifest)
                )
            elif not t_iss:
                exec_trace_issues.append(issue("TYPE", artifact=trace_rel, message="top-level must be object"))
        except Exception as err:
            exec_trace_issues.append(issue("VALIDATOR_INTERNAL_ERROR", pointer="/trace", message=f"trace contract validation error: {err}"))
        all_issues.extend(exec_trace_issues)
        c_tr = _check("trace", exec_trace_issues, {"trace_rows": len(trace_rows) if isinstance(trace_rows, list) else 0})
        checks["trace"] = c_tr.to_dict()
    else:
        _, trace_rows, t_iss = load_workspace_artifact(workspace, trace_rel, kind="jsonl")
        all_issues.extend(t_iss)
        c_tr = validate_trace(trace_rows or [], node_ids, edge_by_id, evidence_ids, manifest, nodes_by_id)
        checks["trace"] = c_tr.to_dict()
        all_issues.extend(c_tr.issues)

    c_numerical = validate_numerical_artifacts(workspace, manifest)
    checks["numerical_artifacts"] = c_numerical.to_dict()
    all_issues.extend(c_numerical.issues)

    # Verify engine_derived branch lineage (model_hash / run_hash / trace_hash) and canonical
    # causal_trace + evidence_ids derived strictly from the branch's validated representative trace
    if isinstance(branches_raw, dict) and isinstance(branches_raw.get("branches"), list):
        model_rel = rel("computational_model", "simulation-model.json")
        run_rel = rel("run_ledger", "simulation-run.json")
        _, model_doc_lin, _ = load_workspace_artifact(workspace, model_rel, kind="json")
        _, run_doc_lin, _ = load_workspace_artifact(workspace, run_rel, kind="json")
        actual_model_hash = model_doc_lin.get("model_hash") if isinstance(model_doc_lin, dict) else None
        actual_run_hash = None
        if isinstance(run_doc_lin, dict):
            actual_run_hash = run_doc_lin.get("result_hash") or (
                (run_doc_lin.get("result") or {}).get("run_hash") if isinstance(run_doc_lin.get("result"), dict) else None
            )
        trace_lin_rel = rel("execution_trace", "") or rel("propagation_trace", "propagation-trace.jsonl")
        trace_lin_path, trace_lin_path_iss = resolve_in_workspace(workspace, trace_lin_rel, must_exist=False, require_file=True)
        actual_trace_hash = (
            sha256_file(trace_lin_path)
            if not trace_lin_path_iss and trace_lin_path is not None and trace_lin_path.is_file()
            else None
        )

        # Deterministic per-branch representative trace replay for Monte Carlo clusters whose
        # representative_run is not embedded in the single-run cold-start execution-trace.json.
        mc_replay_cache: dict[int, list[dict[str, Any]] | None] = {}
        allowed_mc_rep_runs: set[int] = set()
        mc_n_runs = 0
        if isinstance(run_doc_lin, dict) and run_doc_lin.get("mode") == "monte_carlo":
            mc_summary = (run_doc_lin.get("result") or {}).get("summary") if isinstance(run_doc_lin.get("result"), dict) else None
            if isinstance(mc_summary, dict):
                mc_n_runs = int(mc_summary.get("n_runs", 0) or 0)
                for cl in (mc_summary.get("branches") or []):
                    if isinstance(cl, dict):
                        rep_val = cl.get("representative_run")
                        if isinstance(rep_val, str) and re.fullmatch(r"run:\d{1,20}", rep_val.strip()):
                            allowed_mc_rep_runs.add(int(rep_val.strip().split(":", 1)[1]))

        def _replay_mc_branch_steps(rep_run_id: int) -> list[dict[str, Any]] | None:
            if rep_run_id in mc_replay_cache:
                return mc_replay_cache[rep_run_id]
            if not isinstance(run_doc_lin, dict) or run_doc_lin.get("mode") != "monte_carlo":
                mc_replay_cache[rep_run_id] = None
                return None
            if rep_run_id < 0 or (mc_n_runs > 0 and rep_run_id >= mc_n_runs):
                mc_replay_cache[rep_run_id] = None
                return None
            if allowed_mc_rep_runs and rep_run_id not in allowed_mc_rep_runs:
                mc_replay_cache[rep_run_id] = None
                return None
            raw_cfg = run_doc_lin.get("config")
            raw_ticks = run_doc_lin.get("ticks")
            if (
                not isinstance(model_doc_lin, dict)
                or not isinstance(raw_cfg, dict)
                or not isinstance(raw_ticks, int)
                or isinstance(raw_ticks, bool)
                or raw_ticks < 1
            ):
                mc_replay_cache[rep_run_id] = None
                return None
            try:
                fv = str(run_doc_lin.get("formula_version") or model_doc_lin.get("formula_version") or "2.0.0")
                replay_model = model_from_dict(model_doc_lin, formula_version=fv)
                replay_cfg = EngineConfig(**raw_cfg)
                replayed = generate_numerical_execution_trace(
                    replay_model,
                    replay_cfg,
                    ticks=raw_ticks,
                    run_id=rep_run_id,
                    formula_version=fv,
                )
                steps_out = replayed.get("steps") if isinstance(replayed, dict) else None
                mc_replay_cache[rep_run_id] = steps_out if isinstance(steps_out, list) else None
            except Exception:
                mc_replay_cache[rep_run_id] = None
            return mc_replay_cache[rep_run_id]

        branch_lineage_issues: list[Issue] = []
        for b_idx, branch in enumerate(branches_raw["branches"]):
            if not isinstance(branch, dict) or branch.get("derivation") != "engine_derived":
                continue
            b_mh = branch.get("model_hash")
            if isinstance(b_mh, str) and isinstance(actual_model_hash, str) and b_mh != actual_model_hash:
                branch_lineage_issues.append(
                    issue(
                        "STALE_ARTIFACT",
                        pointer=f"/branches/{b_idx}/model_hash",
                        message="engine_derived branch model_hash does not match simulation-model.json",
                        expected=actual_model_hash,
                        actual=b_mh,
                    )
                )
            b_rh = branch.get("run_hash")
            if isinstance(b_rh, str) and isinstance(actual_run_hash, str) and b_rh != actual_run_hash:
                branch_lineage_issues.append(
                    issue(
                        "STALE_ARTIFACT",
                        pointer=f"/branches/{b_idx}/run_hash",
                        message="engine_derived branch run_hash does not match simulation-run.json",
                        expected=actual_run_hash,
                        actual=b_rh,
                    )
                )
            b_th = branch.get("trace_hash")
            if isinstance(b_th, str) and isinstance(actual_trace_hash, str) and b_th != actual_trace_hash:
                branch_lineage_issues.append(
                    issue(
                        "STALE_ARTIFACT",
                        pointer=f"/branches/{b_idx}/trace_hash",
                        message="engine_derived branch trace_hash does not match execution trace",
                        expected=actual_trace_hash,
                        actual=b_th,
                    )
                )
            # Derive canonical causal_trace and evidence_ids strictly from validated representative
            # execution trace for this branch (never union untrusted branch-declared causal_trace).
            dep_res = derive_engine_branch_dependencies(
                representative_run=branch.get("representative_run"),
                trace_doc=trace_doc if isinstance(trace_doc, dict) else None,
                trace_rows=trace_rows if isinstance(trace_rows, list) else [],
                edge_by_id=edge_by_id,
                valid_evidence_ids=evidence_ids,
                replay_run_steps=_replay_mc_branch_steps,
            )
            if not dep_res.get("ok"):
                branch_lineage_issues.append(
                    issue(
                        "FACT_PROVENANCE",
                        pointer=f"/branches/{b_idx}/representative_run",
                        message=f"engine_derived branch has no validated representative execution trace ({dep_res.get('reason')})",
                        actual=branch.get("representative_run"),
                    )
                )
                continue
            expected_ct = list(dep_res["causal_trace"])
            actual_ct_raw = [str(item).strip() for item in ensure_list(branch.get("causal_trace")) if nonempty_str(item)]
            if len(actual_ct_raw) != len(set(actual_ct_raw)) or sorted(set(actual_ct_raw)) != expected_ct:
                branch_lineage_issues.append(
                    issue(
                        "FACT_PROVENANCE",
                        pointer=f"/branches/{b_idx}/causal_trace",
                        message="engine_derived branch causal_trace must match executed edges of its validated representative trace",
                        expected=expected_ct,
                        actual=actual_ct_raw,
                    )
                )
            expected_ev = list(dep_res["evidence_ids"])
            actual_branch_ev = sorted(
                {str(ref).strip() for ref in ensure_list(branch.get("evidence_ids")) if nonempty_str(ref)}
            )
            if actual_branch_ev != expected_ev:
                branch_lineage_issues.append(
                    issue(
                        "FACT_PROVENANCE",
                        pointer=f"/branches/{b_idx}/evidence_ids",
                        message="engine_derived branch evidence_ids must exactly match evidence bound to executed dependencies of its validated representative trace",
                        expected=expected_ev,
                        actual=actual_branch_ev,
                    )
                )
        if branch_lineage_issues:
            all_issues.extend(branch_lineage_issues)
            c_br = _check("branches", [*c_br.issues, *branch_lineage_issues], c_br.metrics)
            checks["branches"] = c_br.to_dict()

    iv_declared = nonempty_str(artifact_paths.get("interventions"))
    iv_rel = str(artifact_paths.get("interventions")) if iv_declared else "interventions.json"
    iv_candidate, _ = resolve_in_workspace(workspace, iv_rel, must_exist=False, require_file=True)
    if iv_declared or (iv_candidate is not None and iv_candidate.is_file()):
        _, iv_raw, iv_load_issues = load_workspace_artifact(workspace, iv_rel, kind="json")
        c_iv = validate_interventions(
            iv_raw,
            node_ids,
            node_scales,
            manifest,
            artifact_name=iv_rel,
            load_issues=iv_load_issues,
        )
        checks["interventions"] = c_iv.to_dict()
        all_issues.extend(c_iv.issues)

    # Material actor audit is an artifact, not a prose claim. Keep the import
    # lazy so packet validation can evolve independently without a cycle.
    _, human_rows, h_iss = load_workspace_artifact(
        workspace,
        rel("human_track_ledger", "human-track-ledger.jsonl"),
        kind="jsonl",
    )
    all_issues.extend(h_iss)
    protocol_issues: list[Issue] = []
    if isinstance(human_rows, list):
        for row_idx, row in enumerate(human_rows):
            if isinstance(row, dict):
                reject_unknown_fields(row, HUMAN_TRACK_LEDGER_FIELDS, f"human-track-ledger/{row_idx}", protocol_issues)
    try:
        from .packets import validate_actor_protocol

        protocol_issues.extend(
            validate_actor_protocol(
                actors,
                human_rows if isinstance(human_rows, list) else [],
                branches=branches_raw.get("branches", []) if isinstance(branches_raw, dict) else [],
                manifest=manifest,
                workspace=workspace,
            )
        )
    except (ImportError, AttributeError) as exc:
        protocol_issues.append(issue("VALIDATION_FAILED", artifact="human-track-ledger.jsonl", message=f"actor protocol validator unavailable: {exc}"))
    except Exception as exc:  # malformed packets must become a structured blocker
        protocol_issues.append(issue("VALIDATION_FAILED", artifact="human-track-ledger.jsonl", message=f"actor protocol validation failed closed: {type(exc).__name__}: {exc}"))
    material_actors = [actor for actor in actors if isinstance(actor, dict) and actor.get("materiality") == "material"]
    if material_actors and not human_rows:
        protocol_issues.append(issue("TRACK_LEDGER", artifact="human-track-ledger.jsonl", message="material actors require non-empty track ledger"))
    c_protocol = _check("actor_protocol", protocol_issues, {"material_actors": len(material_actors), "ledger_rows": len(human_rows or []) if isinstance(human_rows, list) else 0})
    checks["actor_protocol"] = c_protocol.to_dict()
    all_issues.extend(protocol_issues)

    # temporal alias
    temporal_issues = [i for i in all_issues if i.code in {"FUTURE_FACT", "TRACE_TIME", "TIMELINE_MODE", "TEMPORAL_FRAME"}]
    checks["temporal"] = _check("temporal", temporal_issues).to_dict()

    cal_verified = False
    if "numerical_artifacts" in checks and isinstance(checks["numerical_artifacts"], dict):
        num_m = checks["numerical_artifacts"].get("metrics") or {}
        cal_verified = bool(num_m.get("calibration_verified") and num_m.get("beats_baseline"))

    report_rel = rel("final_report", "REPORT.md")
    report_path, report_text, r_iss = load_workspace_artifact(workspace, report_rel, kind="text")
    if require_report or mode == "final":
        all_issues.extend(r_iss)
        if isinstance(report_text, str):
            c_rep = validate_report(report_text, manifest, required=True, calibration_verified=cal_verified)
        else:
            c_rep = _check("report", [issue("MISSING_ARTIFACT", artifact=report_rel, message="report missing")])
        checks["report"] = c_rep.to_dict()
        all_issues.extend(c_rep.issues)

    # Cross-verify checkpoints & applicability against actual workspace artifacts in final mode
    if mode == "final":
        cp_table = evaluate_checkpoint_table(
            workspace,
            manifest,
            checks=checks,
            ev_rows=ev_rows or [],
            nodes=nodes,
            edges=edges,
            actors=actors,
            branches_raw=branches_raw,
            human_rows=human_rows if isinstance(human_rows, list) else [],
            assumption_only_proven=assumption_only_proven,
            require_report=bool(require_report or mode == "final"),
        )
        exec_obj = _mapping(manifest.get("execution"))
        declared_cps = exec_obj.get("checkpoints")
        declared_audit = exec_obj.get("checkpoint_audit")
        cp_cross_issues: list[Issue] = []
        if isinstance(declared_cps, dict):
            audit_map = declared_audit if isinstance(declared_audit, dict) else {}
            existing_error_codes = {
                iss.code for iss in all_issues if getattr(iss, "severity", None) == "error"
            }
            staleness_only_failure = (
                not isinstance(declared_audit, dict)
                and bool(existing_error_codes)
                and existing_error_codes <= {"STALE_ARTIFACT", "TRACK_MISMATCH", "HASH_MISMATCH"}
            )
            for cp_name in sorted(CHECKPOINT_FIELDS):
                eval_entry = cp_table[cp_name]
                exp_applicable = bool(eval_entry["applicable"])
                exp_status = str(eval_entry["status"])
                exp_reason = str(eval_entry["reason"])
                claimed_val = declared_cps.get(cp_name)
                claimed_audit = audit_map.get(cp_name)

                # Two-way cross-check whenever a checkpoint_audit entry is declared
                if isinstance(claimed_audit, dict):
                    audit_applicable = claimed_audit.get("applicable")
                    audit_status = claimed_audit.get("status")
                    audit_reason = claimed_audit.get("reason")
                    expected_bool_from_audit = bool(audit_applicable is True and audit_status == "verified")
                    if claimed_val is not expected_bool_from_audit:
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoint_audit.{cp_name}",
                                message=(
                                    f"checkpoint {cp_name} boolean ({claimed_val}) contradicts checkpoint_audit "
                                    f"(applicable={audit_applicable}, status={audit_status})"
                                ),
                            )
                        )
                    if audit_applicable is not exp_applicable:
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoint_audit.{cp_name}.applicable",
                                message=(
                                    f"checkpoint {cp_name} applicability mismatch: observed applicable={exp_applicable} "
                                    f"({exp_reason})"
                                ),
                                expected=exp_applicable,
                                actual=audit_applicable,
                            )
                        )
                    if audit_status != exp_status:
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoint_audit.{cp_name}.status",
                                message=(
                                    f"checkpoint {cp_name} audit status mismatch: observed status={exp_status} "
                                    f"({exp_reason})"
                                ),
                                expected=exp_status,
                                actual=audit_status,
                            )
                        )
                    if not exp_applicable and audit_reason != exp_reason:
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoint_audit.{cp_name}.reason",
                                message=(
                                    f"checkpoint {cp_name} not_applicable reason must match observed canonical reason"
                                ),
                                expected=exp_reason,
                                actual=audit_reason,
                            )
                        )

                # Cross-check claimed checkpoint boolean against observed workspace predicate
                if claimed_val is False:
                    if exp_applicable:
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoints.{cp_name}",
                                message=f"checkpoint {cp_name} is applicable ({exp_reason}) and cannot be false in final mode",
                            )
                        )
                elif claimed_val is True:
                    if not exp_applicable and (isinstance(declared_audit, dict) or assumption_only_proven):
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoints.{cp_name}",
                                message=f"checkpoint {cp_name} is not applicable ({exp_reason}) and must be false",
                            )
                        )
                    elif exp_applicable and exp_status != "verified":
                        if staleness_only_failure and cp_name in {"human_tracks_completed", "propagated", "validated"}:
                            continue
                        cp_cross_issues.append(
                            issue(
                                "INCOMPLETE",
                                pointer=f"execution.checkpoints.{cp_name}",
                                message=f"checkpoint {cp_name} is marked true without verified artifact evidence: {exp_reason}",
                            )
                        )
        if cp_cross_issues:
            all_issues.extend(cp_cross_issues)
            existing_man_issues = list(c_man.issues)
            checks["manifest"] = _check("manifest", [*existing_man_issues, *cp_cross_issues]).to_dict()

    if not cal_verified:
        ht_rel = rel("human_track_ledger", "human-track-ledger.jsonl")
        ht_p, _ = resolve_in_workspace(workspace, ht_rel, must_exist=False, require_file=True)
        if ht_p and ht_p.is_file():
            ht_rows, _ = load_jsonl_secure(ht_p)
            for h_idx, h_row in enumerate(ht_rows):
                if isinstance(h_row, dict):
                    h_text = str(h_row.get("response") or h_row.get("text") or h_row.get("content") or h_row.get("reasoning") or "")
                    if _has_affirmative_calibrated_probability(h_text):
                        all_issues.append(
                            issue(
                                "VERBAL_PROBABILITY_CONTRADICTION",
                                artifact=ht_rel,
                                pointer=f"/{h_idx}",
                                message="actor response asserts calibrated probability but calibration gate failed or is uncalibrated",
                            )
                        )

    if verify_integrity:
        c_stale = validate_stale(workspace, manifest, require_receipts=require_receipts)
        checks["stale"] = c_stale.to_dict()
        all_issues.extend(c_stale.issues)

    errors = [i for i in all_issues if i.severity == "error"]
    warnings = [i for i in all_issues if i.severity == "warning"]
    status = "fail" if errors else "pass"
    # Assurance cannot be verified if fail; align limited tier/status cleanly
    execution = manifest.get("execution")
    exec_cfg = execution if isinstance(execution, dict) else {}
    research_control = exec_cfg.get("research_control")
    rc_cfg = research_control if isinstance(research_control, dict) else {}
    is_limited = bool(rc_cfg.get("offline_provisional") is True or exec_cfg.get("research_quality") == "limited")
    if status == "fail":
        assurance = "failed"
    elif is_limited:
        assurance = "limited"
    else:
        assurance = "experimental"

    metrics: dict[str, Any] = {}
    for key in ("evidence", "nodes", "edges", "interventions", "actors", "actor_protocol", "branches", "trace", "numerical_artifacts", "stale"):
        if key in checks and isinstance(checks[key], dict):
            metrics.update(checks[key].get("metrics") or {})

    # Artifact digests for receipt
    digests: dict[str, str] = {}
    artifact_defaults: tuple[tuple[str | None, str], ...] = (
        (None, "simulation-manifest.json"),
        ("nodes", "nodes.json"),
        ("edges", "edges.json"),
        ("actors", "actors.json"),
        ("human_track_ledger", "human-track-ledger.jsonl"),
        ("evidence_map", "evidence-map.csv"),
        ("branch_ledger", "branch-ledger.json"),
        ("propagation_trace", "propagation-trace.jsonl"),
        ("final_report", "REPORT.md"),
    )
    for artifact_key, default in artifact_defaults:
        name = default if artifact_key is None else rel(artifact_key, default)
        p, path_issues = resolve_in_workspace(workspace, name, must_exist=False, require_file=True)
        if path_issues or p is None or not p.is_file():
            continue
        try:
            digests[name.replace("\\", "/")] = artifact_integrity_hash(p, name, manifest)
        except ResourceLimitError as exc:
            all_issues.append(exc.issue)
    for optional_key in ("execution_trace", "interventions"):
        opt_name = rel(optional_key, "")
        if not opt_name and optional_key == "interventions" and (workspace / "interventions.json").is_file():
            opt_name = "interventions.json"
        if not opt_name:
            continue
        opt_key_norm = opt_name.replace("\\", "/")
        if opt_key_norm in digests:
            continue
        p, path_issues = resolve_in_workspace(workspace, opt_name, must_exist=False, require_file=True)
        if path_issues or p is None or not p.is_file():
            continue
        try:
            digests[opt_key_norm] = artifact_integrity_hash(p, opt_name, manifest)
        except ResourceLimitError as exc:
            all_issues.append(exc.issue)

    result = {
        "schema_version": SCHEMA_VERSION,
        "validator_version": VALIDATOR_VERSION,
        "validated_at": _utc(),
        "mode": mode,
        "status": status,
        "assurance_status": assurance,
        "checks": {k: (v.get("status") if isinstance(v, dict) else v) for k, v in checks.items()},
        "check_results": checks,
        "metrics": metrics,
        "errors": [i.legacy_string() for i in errors],
        "warnings": [i.legacy_string() for i in warnings],
        "issues": [i.to_dict() for i in all_issues],
        "error_codes": sorted({i.code for i in errors}),
        "artifact_digests": digests,
        "bundle_digest": canonical_hash(digests),
        # Report the workspace's resolved formula, not a hardcoded current
        # value: legacy 2.0 workspaces report 2.0.0, new ones 2.1.0.
        "formula_version": (
            manifest.get("formula_version")
            if manifest.get("formula_version") in SUPPORTED_FORMULA_VERSIONS
            else FORMULA_VERSION
        ),
    }
    return result


def _utc() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fail_result(
    mode: str,
    issues: list[Issue],
    checks: dict[str, Any],
    msg: str,
) -> dict[str, Any]:
    if not any(i.message == msg for i in issues):
        issues.append(issue("MISSING_ARTIFACT", message=msg))
    errors = [i for i in issues if i.severity == "error"]
    return {
        "schema_version": SCHEMA_VERSION,
        "validator_version": VALIDATOR_VERSION,
        "validated_at": _utc(),
        "mode": mode,
        "status": "fail",
        "assurance_status": "failed",
        "checks": checks,
        "check_results": checks,
        "metrics": {},
        "errors": [i.legacy_string() for i in errors],
        "warnings": [],
        "issues": [i.to_dict() for i in issues],
        "error_codes": sorted({i.code for i in errors}),
    }
