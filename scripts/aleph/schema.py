"""Schema constants and strict type helpers for the Aleph artifact schema."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, TypeGuard

from . import SCHEMA_VERSION_2_1, SUPPORTED_SCHEMA_VERSIONS
from .issues import Issue, issue

EPISTEMIC_STATUS = frozenset({"fact", "inference", "simulation", "counterfactual", "assumption"})
# Legacy 1.2 statuses still accepted during dual-read
LEGACY_STATUS = frozenset({"fact", "inference", "simulation", "counterfactual", "proposed", "assumption"})
EDGE_STATUS = frozenset({"proposed", "admitted", "incomplete", "rejected", "deprecated", "inference", "fact", "simulation"})
SIMULATION_MODE = frozenset({"qualitative", "deterministic", "monte_carlo"})
LIKELIHOOD_MODE = frozenset({"deterministic", "relative_weight", "calibrated_probability"})
ASSURANCE_TIER = frozenset({"experimental", "limited", "verified", "calibrated"})
MATERIALITY = frozenset({"material", "non_material"})
SUBJECT_CLASS = frozenset({"public_role_person", "private_person", "minor", "fictional_person", "unknown"})
NODE_TYPES = frozenset({"entity", "event", "factor", "context", "indicator", "claim", "source"})
TIMELINE_MODES = frozenset({"retrospective_counterfactual", "prospective_intervention", "hybrid_projection"})
TIMELINE_LABELS = frozenset({"shared_baseline", "observed_baseline", "simulated_branch"})
RELATION_ALLOWED = frozenset(
    {
        "increases",
        "decreases",
        "enables",
        "inhibits",
        "causes",
        "prevents",
        "mediates",
        "moderates",
        "triggers",
        "amplifies",
        "dampens",
        "feedback",
        "autoregressive",
    }
)
LAG_TYPES = frozenset({"fixed", "uniform", "triangular", "truncated_exponential"})
TRANSFORMS = frozenset({"linear", "elasticity", "identity", "logistic", "threshold"})
GATE_OPS = frozenset({"all", "any", "veto"})
GATE_COMPARE_OPS = frozenset({"gt", "gte", "lt", "lte"})
GATE_FIELDS = frozenset({"op", "conditions"})
GATE_CONDITION_FIELDS = frozenset({"node", "op", "value"})
INPUT_MODES = frozenset({"level", "deviation", "log_ratio"})
RETENTION_UNITS = frozenset({"per_day", "per_tick"})
RETENTION_MODES = frozenset({"baseline", "zero"})
TAIL_CLASSES = frozenset({"normal", "tail_shock"})
SOURCE_TIERS = frozenset({"primary", "authoritative-secondary", "secondary", "tertiary", "user-provided"})
RETRIEVAL_STATUSES = frozenset(
    {"opened", "downloaded", "api", "local-file", "user-provided", "search-snippet", "blocked"}
)
COMPLEXITY_DIMENSIONS = frozenset(
    {
        "temporal_span",
        "domain_breadth",
        "geographic_breadth",
        "actor_density",
        "causal_depth",
        "evidence_uncertainty",
        "stakes",
    }
)
ID_PREFIXES = {
    "node": ("entity:", "event:", "factor:", "context:", "indicator:", "claim:", "source:"),
    "edge": ("causal:", "edge:"),
    "actor": ("actor:",),
    "branch": ("branch:",),
    "evidence": ("evidence:",),
    "assumption": ("assumption:",),
    "packet": ("packet:",),
    "hypothesis": ("hypothesis:",),
    "receipt": ("receipt:",),
}

REPORT_SECTIONS = [
    "executive summary",
    "methodology and scope",
    "baseline and change point",
    "evidence and source quality",
    "causal architecture and propagation",
    "scenario branches",
    "human decision tracks",
    "sensitivity, contradictions, and limitations",
    "validation and audit",
    "source appendix",
    "warnings and next steps",
]

KNOWN_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "simulation_id",
        "created_at",
        "status",
        "change_point",
        "temporal_frame",
        "scope",
        "execution",
        "artifact_paths",
        "assurance_tier",
        "likelihood_mode",
        "simulation_mode",
        "formula_version",
        "artifact_index",
        "validation_receipt",
        "quality_receipt",
        "migration",
        "active_contexts",
        "assumptions",
        "finalization",
        "engine_config",
        "stochastic_shocks",
    }
)

ARTIFACT_PATH_FIELDS = frozenset(
    {
        "nodes",
        "edges",
        "interventions",
        "actors",
        "human_track_ledger",
        "evidence_map",
        "branch_ledger",
        "propagation_trace",
        "execution_trace",
        "validation_report",
        "quality_report",
        "final_report",
        "computational_model",
        "simulation_config",
        "run_manifest",
        "run_ledger",
        "replay_report",
        "sensitivity_report",
        "calibration_report",
        "calibration_bundle",
        "roleplay_receipts",
        "research_import_receipt",
        "evidence_provenance",
        "candidate_nodes",
        "candidate_edges",
        "causal_proposal",
        "causal_review",
        "assumptions",
    }
)
ARTIFACT_INDEX_FIELDS = frozenset({"path", "media_type", "size", "sha256", "hash_scope"})
RECEIPT_REFERENCE_FIELDS = frozenset({"path", "sha256", "bundle_digest", "assurance_tier"})
FINALIZATION_FIELDS = frozenset({"status", "committed_at", "transaction_id"})
ENGINE_CONFIG_FIELDS = frozenset(
    {
        "timestep",
        "scc_solver",
        "jacobi_max_iter",
        "jacobi_abs_tol",
        "jacobi_rel_tol",
        "jacobi_relax",
        "divergence_threshold",
        "max_events",
    }
)
ASSUMPTION_FIELDS = frozenset({"id", "statement"})
MIGRATION_FIELDS = frozenset(
    {"source_schema_version", "target_schema_version", "source_digest", "transforms", "unresolved_fields"}
)

# Strict allowlists — unknown keys fail closed (AC2)
NODE_FIELDS = frozenset(
    {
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
        "sources",
        "status",
        "timeline",
        "probability",
        "confidence",
        "assumption_ref",
        "alternative_explanations",
        "sensitivity",
        "role",
        "datatype",
        "unit",
        "scale",
        "baseline",
        "initial_value",
        "bounds",
        "retention",
        "retention_unit",
        "retention_mode",
        "decay_rate",
        "inertia",
    }
)

EDGE_FIELDS = frozenset(
    {
        "id",
        "from",
        "to",
        "relation",
        "sign",
        "base_strength",
        "confidence",
        "evidence_confidence",
        "mechanism",
        "lag_distribution",
        "lag_ticks",
        "lag_unit",
        "lag_duration",
        "lag_conversion_policy",
        "context_modifiers",
        "evidence",
        "assumption_ref",
        "status",
        "transform",
        "input_mode",
        "transform_parameters",
        "effect_distribution",
        "integration",
        "effect_parameter",
        "existence_prob",
        "feedback_policy",
        "saturation",
        "effect_size",
        "gate",
    }
)

# Schema 2.1.0 additive node surface: type-specific ``details`` plus a
# namespaced ``extensions`` object. Universal NODE_FIELDS stay unchanged so
# 2.0.0 artifacts keep their exact contract.
NODE_V2_1_EXTRA_FIELDS = frozenset({"details", "extensions"})
NODE_DETAILS_FIELDS: dict[str, frozenset[str]] = {
    "entity": frozenset(
        {"entity_type", "attributes", "decision_patterns", "relationships", "behavioral_drivers"}
    ),
    "event": frozenset(
        {
            "start_time",
            "end_time",
            "duration",
            "actors",
            "location",
            "caused_by",
            "causes",
            "significance",
        }
    ),
    "factor": frozenset(
        {
            "unit",
            "frequency",
            "range",
            "value_at_change_point",
            "trend",
            "thresholds",
            "indicators",
        }
    ),
    "context": frozenset(
        {
            "active_conditions",
            "historical_instances",
            "typical_effects",
            "activation_thresholds",
        }
    ),
    "indicator": frozenset(
        {
            "measures",
            "source_organization",
            "unit",
            "frequency",
            "current_value",
            "current_date",
            "historical_range",
        }
    ),
    "claim": frozenset(
        {
            "statement",
            "source",
            "quote_or_value",
            "quote_status",
            "page_or_section",
            "about",
            "supports",
            "contradicts",
        }
    ),
    "source": frozenset(
        {
            "source_type",
            "author",
            "published_date",
            "url",
            "file_path",
            "reliability_score",
            "reliability_rationale",
            "covers",
        }
    ),
}
# Extension keys must be namespaced (at least one "." or "/" separator between
# non-empty segments), e.g. "org.example/finding" or "vendor.feature".
EXTENSION_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)+$")

LAG_FIELDS = frozenset({"type", "min", "max", "mode", "fixed", "rate", "mean"})
CONTEXT_MODIFIER_FIELDS = frozenset({"context", "multiplier", "rationale", "active"})
TRANSFORM_PARAMETER_FIELDS = frozenset(
    {"midpoint", "steepness", "mode", "threshold", "deadband", "theta_on", "theta_off"}
)

ACTOR_FIELDS = frozenset(
    {
        "id",
        "person_node",
        "public_role",
        "scope_note",
        "materiality",
        "subject_class",
        "actor_basis",
        "assumptions",
        "living_status",
        "evidence_ids",
        "research_track",
        "roleplay_track",
        "adjudication",
        "decision_patterns",
        "predicted_responses",
        "biographical_foundation",
        "stated_beliefs",
        "institutional_constraints",
        "relationships",
        "crisis_behavior",
        "uncertainty_factors",
        "decision_graph",
    }
)

BRANCH_LEDGER_FIELDS = frozenset(
    {
        "schema_version",
        "likelihood_mode",
        "calibrated",
        "branches",
        "calibration",
        "unresolved_mass",
        "tail_coverage",
    }
)

BRANCH_FIELDS = frozenset(
    {
        "id",
        "name",
        "probability",
        "relative_weight",
        "likelihood_mode",
        "summary",
        "causal_trace",
        "key_decision_points",
        "end_state",
        "leading_indicators",
        "disconfirming_conditions",
        "evidence_ids",
        "confidence",
        "warnings",
        "stress",
        "tail",
        "tail_class",
        "method",
        "sample_count",
        "interval",
        "calibration_policy_ref",
        "representative_run",
        "model_hash",
        "run_hash",
        "derivation",
        "engine_cluster_id",
        "member_count",
        "trace_hash",
        "common_edges",
        "distinguishing_parameters",
        "unresolved_mass",
    }
)

TRACE_ROW_FIELDS = frozenset(
    {
        "step",
        "time",
        "edge_id",
        "from",
        "to",
        "input_effect",
        "input_change",
        "output_effect",
        "noise",
        "amplification",
        "amplification_ratio",
        "mechanism",
        "evidence_ids",
        "formula_version",
        "butterfly_pattern",
        "sample_refs",
        "run_id",
        "tick",
        "source_tick",
        "source_state",
        "target_state",
        "sampled_strength",
        "resolved_transform_parameters",
        "threshold_active_before",
        "threshold_active_after",
        "integrated_effect",
        "target_retention_factor",
        "input_mode",
        "source_baseline",
        "gate_multiplier",
        "hash_chain",
    }
)

NODE_STATE_FIELDS = frozenset({"summary", "value", "unit", "category", "lower", "upper"})
NODE_TRIGGER_FIELDS = frozenset({"kind", "description", "source", "magnitude"})
NODE_SENSITIVITY_FIELDS = frozenset({"level", "drivers"})
EFFECT_PARAMETER_FIELDS = frozenset(
    {
        "kind",
        "reference_value",
        "distribution",
        "parameters",
        "unit",
        "source_ref",
        "lower",
        "upper",
    }
)
BRANCH_END_STATE_FIELDS = frozenset({"time", "summary", "outcomes", "values"})
LEADING_INDICATOR_FIELDS = frozenset({"node", "direction", "window", "predicate"})
CALIBRATION_FIELDS = frozenset(
    {
        "method",
        "sample_count",
        "interval",
        "calibration_policy_ref",
        "model_version",
        "formula_version",
        "model_hash",
        "hindcast_report_ref",
    }
)
HUMAN_TRACK_LEDGER_FIELDS = frozenset(
    {
        "actor_id",
        "track",
        "execution_mode",
        "agent_ref",
        "execution_id",
        "started_at",
        "completed_at",
        "input_artifact",
        "input_hash",
        "output_artifact",
        "output_hash",
        "receipt_id",
        "receipt_hash",
        "previous_receipt_hash",
        "receipt_attestation",
        "receipt_ref",
        "status",
    }
)

EVIDENCE_COLUMNS = frozenset(
    {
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
    }
)

# Nested manifest objects
TEMPORAL_FRAME_FIELDS = frozenset(
    {
        "mode",
        "observation_cutoff",
        "simulation_start",
        "simulation_end",
        "timestep",
        "future_projection",
        "calibration_strategy",
        "monitoring_indicators",
    }
)
CHANGE_POINT_FIELDS = frozenset(
    {
        "type",
        "target",
        "description",
        "magnitude",
        "value",
        "op",
        "start_tick",
        "end_tick",
        "release_policy",
        "time",
        "location",
        "assumption_ref",
    }
)
INTERVENTION_FIELDS = frozenset(
    {
        "id",
        "target",
        "op",
        "value",
        "start_tick",
        "end_tick",
        "release_policy",
    }
)
INTERVENTION_OPS = frozenset({"set", "add", "multiply"})
INTERVENTION_RELEASE_POLICIES = frozenset({"retain", "reset_baseline"})
SCOPE_FIELDS = frozenset({"horizon", "domains", "geographies"})
EXECUTION_FIELDS = frozenset(
    {
        "adaptive_scope",
        "research_quality",
        "research_control",
        "d_research",
        "subagents",
        "repair_cycles_completed",
        "checkpoints",
        "checkpoint_audit",
    }
)
ADAPTIVE_SCOPE_FIELDS = frozenset(
    {
        "assessed",
        "overall_complexity",
        "dimensions",
        "rationale",
        "decomposition",
    }
)
DECOMPOSITION_FIELDS = frozenset(
    {
        "subquestions",
        "critical_paths",
        "research_waves_completed",
    }
)
RESEARCH_CONTROL_FIELDS = frozenset(
    {
        "policy",
        "sources_examined",
        "saturation_reached",
        "consecutive_no_new_material_claims",
        "stop_reason",
        "unresolved_critical_gaps",
        "next_wave_queue",
        "offline_provisional",
        "offline_reason",
        "offline_note",
    }
)
D_RESEARCH_FIELDS = frozenset({"status", "invoked", "path", "package_major", "ledger_ref"})
SUBAGENTS_FIELDS = frozenset({"status", "tool", "detection_method", "fallback_reason"})
CHECKPOINT_FIELDS = frozenset(
    {
        "initialized",
        "scope_assessed",
        "baseline_researched",
        "human_tracks_completed",
        "graph_built",
        "propagated",
        "branched",
        "validated",
    }
)
CHECKPOINT_AUDIT_ENTRY_FIELDS = frozenset({"applicable", "status", "reason", "artifacts"})

# Nested actor objects
RESEARCH_TRACK_FIELDS = frozenset(
    {
        "status",
        "execution_mode",
        "agent_ref",
        "started_at",
        "completed_at",
        "artifact",
        "notes",
        "isolation_note",
        "preferred_tool",
        "claims",
        "execution_id",
    }
)
ROLEPLAY_TRACK_FIELDS = frozenset(
    {
        "status",
        "execution_mode",
        "agent_ref",
        "started_at",
        "completed_at",
        "artifact",
        "notes",
        "isolation_note",
        "knowledge_cutoff",
        "dossier_evidence_ids",
        "hypotheses",
        "execution_id",
        "packet_hash",
    }
)
ADJUDICATION_FIELDS = frozenset(
    {
        "method",
        "calibrated",
        "results",
        "owner",
        "accepted_hypotheses",
        "rejected_hypotheses",
        "confidence_cap",
        "rule",
        "evidence_refs",
        "base_rate_refs",
        "sample_count",
        "interval",
        "calibration_policy_ref",
        "disagreement_log",
    }
)
ADJUDICATION_RESULT_FIELDS = frozenset(
    {
        "action",
        "hypothesis_ref",
        "likelihood_mode",
        "relative_weight",
        "probability",
        "method",
        "evidence_refs",
        "base_rate_refs",
        "sample_count",
        "interval",
        "calibration_policy_ref",
    }
)
RESEARCH_CLAIM_FIELDS = frozenset(
    {
        "id",
        "claim",
        "evidence_ids",
        "confidence",
        "available_at",
        "access_basis",
    }
)
ROLEPLAY_HYPOTHESIS_FIELDS = frozenset(
    {
        "id",
        "action",
        "reasoning",
        "private_motive",
        "status",
        "evidence_ids",
        "probability",
        "relative_weight",
        "constraints_applied",
        "triggers",
        "known_unknowns",
    }
)
PREDICTED_RESPONSE_FIELDS = frozenset(
    {
        "action",
        "probability",
        "relative_weight",
        "reasoning",
        "status",
        "confidence",
    }
)


def is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> TypeGuard[int | float]:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        try:
            return math.isfinite(float(value))
        except (OverflowError, TypeError, ValueError):
            return False
    return False


def refuse_string_number(value: Any, pointer: str, issues: list[Issue]) -> float | None:
    """Accept only real numbers; refuse string coercion."""
    if isinstance(value, str):
        issues.append(
            issue(
                "COERCION_REFUSED",
                pointer=pointer,
                message="string cannot be coerced to number",
                actual=value,
            )
        )
        return None
    if isinstance(value, bool):
        issues.append(
            issue("COERCION_REFUSED", pointer=pointer, message="bool is not a number", actual=value)
        )
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, TypeError, ValueError):
            number = math.inf
        if not math.isfinite(number):
            issues.append(issue("NON_FINITE", pointer=pointer, message="NaN/Infinity refused", actual=value))
            return None
        return number
    issues.append(issue("TYPE", pointer=pointer, message="must be a finite number", actual=type(value).__name__))
    return None


def refuse_string_bool(value: Any, pointer: str, issues: list[Issue]) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        issues.append(
            issue("COERCION_REFUSED", pointer=pointer, message="string cannot be coerced to bool", actual=value)
        )
        return None
    issues.append(issue("TYPE", pointer=pointer, message="must be boolean", actual=type(value).__name__))
    return None


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        normalized = value.strip()
        if re.fullmatch(r"\d{4}", normalized):
            normalized = f"{normalized}-01-01"
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


_DURATION_RE = re.compile(
    r"^P(?=\d|T\d)(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?"
    r"(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def parse_duration_seconds(value: Any) -> float | None:
    """Parse the supported non-negative ISO-8601 duration subset.

    Calendar years/months are normalized to 365/30 days for ordering and lag
    lower-bound checks; artifacts retain the original duration string.
    """
    if not isinstance(value, str):
        return None
    match = _DURATION_RE.fullmatch(value.strip())
    if not match:
        return None
    parts = {name: float(raw or 0) for name, raw in match.groupdict().items()}
    days = parts["years"] * 365 + parts["months"] * 30 + parts["weeks"] * 7 + parts["days"]
    return days * 86400 + parts["hours"] * 3600 + parts["minutes"] * 60 + parts["seconds"]


_COMPACT_TIMESTEP_RE = re.compile(r"^(?P<value>\d+(?:\.\d+)?)(?P<unit>[yYwWdDhHsS]|M)$")


def parse_timestep_seconds(value: Any) -> float | None:
    """Parse a positive timestep duration from ISO-8601 (``P1M``) or compact form (``1d``)."""
    iso_seconds = parse_duration_seconds(value)
    if iso_seconds is not None:
        return iso_seconds if math.isfinite(iso_seconds) and iso_seconds > 0 else None
    if not isinstance(value, str):
        return None
    match = _COMPACT_TIMESTEP_RE.fullmatch(value.strip())
    if not match:
        return None
    amount = float(match.group("value"))
    unit = match.group("unit")
    multipliers = {
        "y": 365 * 86400,
        "Y": 365 * 86400,
        "M": 30 * 86400,
        "w": 7 * 86400,
        "W": 7 * 86400,
        "d": 86400,
        "D": 86400,
        "h": 3600,
        "H": 3600,
        "s": 1,
        "S": 1,
    }
    seconds = amount * multipliers[unit]
    return seconds if math.isfinite(seconds) and seconds > 0 else None


_SINGLE_CALENDAR_UNIT_RE = re.compile(r"^P(?P<val>\d+(?:\.\d+)?)(?P<unit>[DWMY])$")

SUPPORTED_LAG_UNITS = frozenset({"ticks", "days", "weeks", "months", "quarters", "years"})
CALENDAR_LAG_UNITS = frozenset({"weeks", "months", "quarters", "years"})
KNOWN_LAG_CONVERSION_POLICIES = frozenset(
    {
        "explicit_ticks",
        "exact_calendar_ratio",
        "calendar_ratio_round_half_up",
        "fixed_seconds_30d_month_365d_year_exact",
        "fixed_seconds_30d_month_365d_year_round_half_up",
        "default_daily_tick_30d_month_365d_year",
    }
)


def parse_calendar_unit_count(iso_text: str) -> tuple[float, str] | None:
    """Parse single-unit ISO date duration (e.g. ``P2M``, ``P1W``, ``P3D``, ``P1Y``)."""
    if not isinstance(iso_text, str):
        return None
    m = _SINGLE_CALENDAR_UNIT_RE.fullmatch(iso_text.strip())
    if not m:
        return None
    return float(m.group("val")), m.group("unit")


def convert_lag_duration_to_ticks(iso_duration: str, timestep: str | None) -> tuple[int | None, str]:
    """Convert physical ISO duration into integer ticks with explicit calendar & rounding policy.

    Returns ``(ticks, policy_name)``. Returns ``(None, reason)`` if duration/timestep is unsupported.
    """
    dur_parsed = parse_calendar_unit_count(iso_duration)
    if timestep is None or not str(timestep).strip():
        secs = parse_duration_seconds(iso_duration)
        if secs is None:
            return None, "unsupported_duration"
        days = secs / 86400.0
        ticks = max(0, int(math.floor(days + 0.5))) if days > 0 else 0
        return ticks, "default_daily_tick_30d_month_365d_year"

    step_str = str(timestep).strip()
    step_parsed = parse_calendar_unit_count(step_str)
    if dur_parsed is not None and step_parsed is not None:
        d_val, d_unit = dur_parsed
        s_val, s_unit = step_parsed
        if d_unit == s_unit:
            ratio = d_val / s_val
            if abs(ratio - round(ratio)) < 1e-9:
                return max(0, int(round(ratio))), "exact_calendar_ratio"
            ticks = max(1, int(math.floor(ratio + 0.5))) if ratio > 0 else 0
            return ticks, "calendar_ratio_round_half_up"
        if {d_unit, s_unit} <= {"M", "Y"}:
            d_months = d_val * (12 if d_unit == "Y" else 1)
            s_months = s_val * (12 if s_unit == "Y" else 1)
            ratio = d_months / s_months
            if abs(ratio - round(ratio)) < 1e-9:
                return max(0, int(round(ratio))), "exact_calendar_ratio"
            ticks = max(1, int(math.floor(ratio + 0.5))) if ratio > 0 else 0
            return ticks, "calendar_ratio_round_half_up"
        if {d_unit, s_unit} <= {"D", "W"}:
            d_days = d_val * (7 if d_unit == "W" else 1)
            s_days = s_val * (7 if s_unit == "W" else 1)
            ratio = d_days / s_days
            if abs(ratio - round(ratio)) < 1e-9:
                return max(0, int(round(ratio))), "exact_calendar_ratio"
            ticks = max(1, int(math.floor(ratio + 0.5))) if ratio > 0 else 0
            return ticks, "calendar_ratio_round_half_up"

    dur_secs = parse_duration_seconds(iso_duration)
    step_secs = parse_timestep_seconds(step_str)
    if dur_secs is None or step_secs is None or step_secs <= 0:
        return None, "unsupported_calendar_or_timestep"
    ratio = dur_secs / step_secs
    if abs(ratio - round(ratio)) < 1e-9:
        return max(0, int(round(ratio))), "fixed_seconds_30d_month_365d_year_exact"
    ticks = max(1, int(math.floor(ratio + 0.5))) if ratio > 0 else 0
    return ticks, "fixed_seconds_30d_month_365d_year_round_half_up"


def _canonical_unit_matches_duration(lag_unit: str, iso_duration: str) -> bool:
    if lag_unit == "ticks":
        return False
    parsed = parse_calendar_unit_count(iso_duration)
    if parsed is None:
        return lag_unit in {"days", "weeks", "months", "quarters", "years"}
    val, iso_unit = parsed
    if iso_unit == "D":
        return lag_unit == "days"
    if iso_unit == "W":
        return lag_unit == "weeks"
    if iso_unit == "M":
        if lag_unit == "months":
            return True
        if lag_unit == "quarters":
            return abs(val % 3.0) < 1e-9
        return False
    if iso_unit == "Y":
        return lag_unit == "years"
    return False


def check_annotated_edge_lag_consistency(
    edge: dict[str, Any],
    *,
    timestep: str | None = None,
    pointer_prefix: str = "",
) -> list[dict[str, Any]]:
    """Validate annotated edge lag metadata against workspace timestep using shared conversion rules.

    Unannotated legacy edges (no ``lag_duration``, no ``lag_conversion_policy``, and ``lag_unit``
    absent or in ``{"days", "ticks"}``) return an empty list so legacy behavior stays untouched.
    """
    violations: list[dict[str, Any]] = []
    raw_unit = edge.get("lag_unit")
    raw_dur = edge.get("lag_duration")
    raw_policy = edge.get("lag_conversion_policy")
    raw_ticks = edge.get("lag_ticks")

    has_dur = raw_dur is not None
    has_policy = raw_policy is not None
    has_cal_unit = isinstance(raw_unit, str) and raw_unit in CALENDAR_LAG_UNITS

    if not has_dur and not has_policy and not has_cal_unit:
        return violations

    def _ptr(field: str) -> str:
        return f"{pointer_prefix}/{field}" if pointer_prefix else field

    if raw_unit is not None and (not isinstance(raw_unit, str) or raw_unit not in SUPPORTED_LAG_UNITS):
        violations.append(
            {
                "pointer": _ptr("lag_unit"),
                "message": "unsupported lag unit",
                "expected": sorted(SUPPORTED_LAG_UNITS),
                "actual": raw_unit,
            }
        )
        return violations

    if has_policy:
        if not isinstance(raw_policy, str) or raw_policy not in KNOWN_LAG_CONVERSION_POLICIES:
            violations.append(
                {
                    "pointer": _ptr("lag_conversion_policy"),
                    "message": "unknown or unsupported lag_conversion_policy",
                    "expected": sorted(KNOWN_LAG_CONVERSION_POLICIES),
                    "actual": raw_policy,
                }
            )
            return violations

    if raw_policy == "explicit_ticks":
        if raw_unit is not None and raw_unit != "ticks":
            violations.append(
                {
                    "pointer": _ptr("lag_unit"),
                    "message": "explicit_ticks lag_conversion_policy requires lag_unit='ticks'",
                    "expected": "ticks",
                    "actual": raw_unit,
                }
            )
        if has_dur:
            violations.append(
                {
                    "pointer": _ptr("lag_duration"),
                    "message": "explicit_ticks lag_conversion_policy cannot declare physical lag_duration",
                    "expected": None,
                    "actual": raw_dur,
                }
            )
        if type(raw_ticks) is not int or raw_ticks < 0:
            violations.append(
                {
                    "pointer": _ptr("lag_ticks"),
                    "message": "explicit_ticks requires a non-negative integer lag_ticks",
                    "expected": "non-negative int",
                    "actual": raw_ticks,
                }
            )
        return violations

    # Physical lag annotation path
    if not isinstance(raw_dur, str) or parse_duration_seconds(raw_dur) is None:
        violations.append(
            {
                "pointer": _ptr("lag_duration"),
                "message": "annotated physical lag requires a valid ISO-8601 lag_duration",
                "expected": "ISO-8601 duration (e.g. P2M, P2W, P3D)",
                "actual": raw_dur,
            }
        )
        return violations

    if isinstance(raw_unit, str) and not _canonical_unit_matches_duration(raw_unit, raw_dur):
        violations.append(
            {
                "pointer": _ptr("lag_unit"),
                "message": f"lag_unit '{raw_unit}' is inconsistent with lag_duration '{raw_dur}'",
                "expected": raw_dur,
                "actual": raw_unit,
            }
        )

    lag_dist = edge.get("lag_distribution")
    if isinstance(lag_dist, dict) and lag_dist.get("type") == "fixed" and isinstance(lag_dist.get("fixed"), str):
        fixed_secs = parse_duration_seconds(lag_dist["fixed"])
        dur_secs = parse_duration_seconds(raw_dur)
        if fixed_secs is None or dur_secs is None or abs(fixed_secs - dur_secs) > 1e-6:
            violations.append(
                {
                    "pointer": _ptr("lag_distribution/fixed"),
                    "message": f"lag_distribution.fixed '{lag_dist.get('fixed')}' disagrees with lag_duration '{raw_dur}'",
                    "expected": raw_dur,
                    "actual": lag_dist.get("fixed"),
                }
            )

    if timestep is not None and str(timestep).strip():
        expected_ticks, expected_policy = convert_lag_duration_to_ticks(raw_dur, str(timestep).strip())
        if expected_ticks is None:
            violations.append(
                {
                    "pointer": _ptr("lag_duration"),
                    "message": f"cannot convert lag_duration '{raw_dur}' under timestep '{timestep}' ({expected_policy})",
                    "expected": timestep,
                    "actual": raw_dur,
                }
            )
            return violations
        if raw_ticks is not None and (type(raw_ticks) is not int or raw_ticks != expected_ticks):
            violations.append(
                {
                    "pointer": _ptr("lag_ticks"),
                    "message": (
                        f"annotated lag_ticks ({raw_ticks}) disagrees with lag_duration '{raw_dur}' "
                        f"under timestep '{timestep}' (expected {expected_ticks})"
                    ),
                    "expected": expected_ticks,
                    "actual": raw_ticks,
                }
            )
        if has_policy and raw_policy != expected_policy:
            violations.append(
                {
                    "pointer": _ptr("lag_conversion_policy"),
                    "message": (
                        f"lag_conversion_policy '{raw_policy}' disagrees with canonical policy '{expected_policy}' "
                        f"for lag_duration '{raw_dur}' under timestep '{timestep}'"
                    ),
                    "expected": expected_policy,
                    "actual": raw_policy,
                }
            )
    elif raw_policy == "default_daily_tick_30d_month_365d_year":
        expected_ticks, _ = convert_lag_duration_to_ticks(raw_dur, None)
        if expected_ticks is not None and raw_ticks is not None and (type(raw_ticks) is not int or raw_ticks != expected_ticks):
            violations.append(
                {
                    "pointer": _ptr("lag_ticks"),
                    "message": f"annotated lag_ticks ({raw_ticks}) disagrees with default daily conversion ({expected_ticks}) for '{raw_dur}'",
                    "expected": expected_ticks,
                    "actual": raw_ticks,
                }
            )
    return violations


def has_id_prefix(value: Any, kind: str) -> bool:
    return nonempty_str(value) and any(str(value).startswith(prefix) for prefix in ID_PREFIXES[kind])


def reject_unknown_fields(obj: dict[str, Any], allowed: set[str] | frozenset[str], pointer: str, issues: list[Issue]) -> None:
    unknown = set(obj) - set(allowed)
    for key in sorted(unknown):
        issues.append(
            issue("UNKNOWN_FIELD", pointer=f"{pointer}.{key}", message="unknown field refused", actual=key)
        )


def unit_interval(value: Any, pointer: str, issues: list[Issue]) -> float | None:
    num = refuse_string_number(value, pointer, issues)
    if num is None:
        return None
    if not 0.0 <= num <= 1.0:
        issues.append(issue("RANGE", pointer=pointer, message="must be within [0, 1]", actual=num))
    return num


def nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def ensure_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def schema_is_current(version: Any) -> bool:
    return isinstance(version, str) and version in SUPPORTED_SCHEMA_VERSIONS


def schema_is_v2_1(version: Any) -> bool:
    return isinstance(version, str) and version == SCHEMA_VERSION_2_1


def schema_is_legacy(version: Any) -> bool:
    return isinstance(version, str) and version in {"1.2.0", "1.1.0"}


RUN_REF_ID_RE = re.compile(r"^run:(\d{1,20})$")


def parse_run_ref_id(value: Any) -> int | None:
    """Parse canonical 'run:<int>' reference into a non-negative integer run ID."""
    if not isinstance(value, str):
        return None
    match = RUN_REF_ID_RE.fullmatch(value.strip())
    return int(match.group(1)) if match is not None else None


def match_trace_edge_id(raw_edge_id: Any, edge_by_id: dict[str, Any]) -> str | None:
    """Resolve a trace step edge_id to its canonical key in edge_by_id."""
    if not isinstance(raw_edge_id, str):
        return None
    eid = raw_edge_id.strip()
    if not eid:
        return None
    if eid in edge_by_id:
        return eid
    if ":" in eid:
        bare = eid.split(":", 1)[1]
        if bare in edge_by_id:
            return bare
    else:
        for prefix in ("causal:", "edge:"):
            candidate = f"{prefix}{eid}"
            if candidate in edge_by_id:
                return candidate
    return None


def trace_step_run_ids(step: dict[str, Any]) -> set[int]:
    """Return the run ID(s) addressed by a JSON execution-trace step or legacy JSONL row."""
    run_ids: set[int] = set()
    if "sample_id" in step:
        sid = step.get("sample_id")
        if isinstance(sid, int) and not isinstance(sid, bool) and sid >= 0:
            run_ids.add(sid)
        return run_ids
    rid = step.get("run_id")
    if isinstance(rid, int) and not isinstance(rid, bool) and rid >= 0:
        run_ids.add(rid)
    refs = step.get("sample_refs")
    if isinstance(refs, list):
        for ref in refs:
            parsed = parse_run_ref_id(ref)
            if parsed is not None:
                run_ids.add(parsed)
    return run_ids


def derive_engine_branch_dependencies(
    *,
    representative_run: Any,
    trace_doc: dict[str, Any] | None,
    trace_rows: list[Any] | None,
    edge_by_id: dict[str, Any],
    valid_evidence_ids: set[str],
    replay_run_steps: Any = None,
) -> dict[str, Any]:
    """Derive canonical engine_derived branch causal_trace and evidence_ids from the
    validated representative execution trace for that specific branch.

    Rules:
    - Never union untrusted branch-declared causal_trace edges.
    - Never silently union steps belonging to unrelated representative runs.
    - Do NOT filter delivered steps on nonzero delta/contribution (zero-delta
      delivered/blocked-target steps remain executed causal dependencies).
    - Inherit ONLY genuine evidence IDs bound to the executed dependency edges.
    """
    rep_run_id = parse_run_ref_id(representative_run)
    if rep_run_id is None:
        return {
            "ok": False,
            "reason": "MISSING_REPRESENTATIVE_RUN",
            "representative_run": representative_run,
            "source": "none",
            "executed_edge_ids": [],
            "causal_trace": [],
            "evidence_ids": [],
        }

    rows = [s for s in (trace_rows or []) if isinstance(s, dict)]
    matching_steps = [s for s in rows if rep_run_id in trace_step_run_ids(s)]
    trace_doc_run_id = parse_run_ref_id(trace_doc.get("run_id")) if isinstance(trace_doc, dict) else None

    if matching_steps:
        selected_steps = matching_steps
        source = "artifact_trace"
    elif trace_doc_run_id == rep_run_id:
        selected_steps = []
        source = "artifact_trace_empty"
    elif callable(replay_run_steps):
        replayed = replay_run_steps(rep_run_id)
        if isinstance(replayed, list):
            selected_steps = [s for s in replayed if isinstance(s, dict)]
            source = "replayed_representative_run"
        else:
            return {
                "ok": False,
                "reason": "REPRESENTATIVE_TRACE_UNAVAILABLE",
                "representative_run": f"run:{rep_run_id}",
                "source": "none",
                "executed_edge_ids": [],
                "causal_trace": [],
                "evidence_ids": [],
            }
    else:
        return {
            "ok": False,
            "reason": "REPRESENTATIVE_TRACE_UNAVAILABLE",
            "representative_run": f"run:{rep_run_id}",
            "source": "none",
            "executed_edge_ids": [],
            "causal_trace": [],
            "evidence_ids": [],
        }

    executed_set: set[str] = set()
    for step in selected_steps:
        matched = match_trace_edge_id(step.get("edge_id"), edge_by_id)
        if matched is not None:
            executed_set.add(matched)

    dep_edge_ids = sorted(executed_set)
    ev_set: set[str] = set()
    for eid in dep_edge_ids:
        edge_obj = edge_by_id.get(eid)
        if isinstance(edge_obj, dict):
            for raw_ev in ensure_list(edge_obj.get("evidence")):
                if nonempty_str(raw_ev):
                    ev_id = str(raw_ev).strip()
                    if ev_id in valid_evidence_ids:
                        ev_set.add(ev_id)

    return {
        "ok": True,
        "reason": "OK",
        "representative_run": f"run:{rep_run_id}",
        "source": source,
        "executed_edge_ids": dep_edge_ids,
        "causal_trace": list(dep_edge_ids),
        "evidence_ids": sorted(ev_set),
    }

