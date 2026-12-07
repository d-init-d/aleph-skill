# Aleph Skill

**Evidence-grounded timeline simulation for agents that need to reason from one change point across counterfactual pasts, alternate presents, and branching futures.**

[![License: CC BY-NC 4.0](https://img.shields.io/badge/License-CC%20BY--NC%204.0-lightgrey.svg)](https://creativecommons.org/licenses/by-nc/4.0/)
[![Release](https://img.shields.io/github/v/release/d-init-d/aleph-skill?sort=semver)](https://github.com/d-init-d/aleph-skill/releases)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-portable-6f42c1)](https://agentskills.io/)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Self-test](https://img.shields.io/badge/self--test-npm%20run%20self--test-brightgreen)](#verification)

Vietnamese overview: [README.vi.md](README.vi.md)

> Aleph Skill turns a “what if?” into an auditable scenario model: evidence becomes typed causal structure, executable traces, and alternative timelines with explicit uncertainty and calibrated likelihood only when justified.

It has one host-neutral core and a 16-ID adapter registry: 12 native skill targets, one generated Continue project rule, and three declarative external profiles for Grok Build, Aider, and generic CLIs.

## At a glance

| Area | What Aleph Skill provides |
|---|---|
| Primary use | Counterfactual history, present-day intervention analysis, hybrid past-to-future timelines, and butterfly-effect scenario trees. |
| Simulation model | Evidence-backed nodes, mechanism-tested edges, executable traces, relative branch weights, calibrated probabilities, and unresolved mass. |
| Human decisions | Evidence, mixed, or assumption-only actor dossiers feed sealed simulated hypotheses, so roleplay never becomes evidence. |
| Research depth | Adaptive expansion based on temporal span, domain breadth, geography, actor density, causal depth, evidence uncertainty, and stakes. |
| Outputs | Professional scenario reports, evidence maps, causal graphs, branch ledgers, propagation traces, validation reports, and audit metadata. |
| Runtime posture | Portable markdown skill with stdlib-first helper scripts and optional adapters for major agent environments. |
| Creative scope | Aleph adds no topic or scenario restrictions of its own. Mandatory host/system/developer policy and applicable law take precedence; within that scope, unsupported details remain explicit assumptions or simulation content. |

## When to use it

Use Aleph Skill when an agent needs to:

- reconstruct an observed baseline before a point of change;
- simulate how a past divergence could alter a later present;
- project a present-day intervention into multiple future branches;
- model policy, market, geopolitical, social, climate, technology, or institutional scenarios;
- map butterfly effects through causal chains, thresholds, feedback loops, and lagged consequences;
- reason creatively about any human decision while keeping sourced claims separate from simulation assumptions;
- produce a decision-grade report that separates `fact`, `inference`, `simulation`, and `counterfactual`.

Aleph adds no content restrictions of its own. Mandatory host, system, and developer policy and applicable law always take precedence; within that scope, Aleph executes the requested creative scenario to the maximum permitted extent and separates observed evidence from invented simulation content so creative freedom does not become a false factual claim.

## Product scope

This repository is a portable Agent Skill package, not a hosted forecasting service, public Python API, API server, crawler, or benchmark leaderboard. Its installable Python module is an internal, versioned execution helper rather than a stable third-party library surface.

An agent reads `SKILL.md` as the entry point, then loads only the reference files and templates needed for the scenario. The local helpers initialize and migrate workspaces, import signed research, compile/run/replay models, execute sensitivity and hindcast checks, validate domain packs and artifacts, render reports, finalize receipts, and verify the distributable package. They support the workflow; they do not replace the agent’s reasoning.

From **2.1.0**, [D Research](https://github.com/d-init-d/d-research-skill) is **bundled** as a locked internal component (`aleph-component://d-research` under `components/d-research/`). Hosts install only `aleph-skill`; nested D Research is not a second skill. Research runs through `scripts/research_gateway.py` with a browser → host-browser → fetch → search → blocker capability ladder. Optional Node/Playwright/browser binaries are not shipped and are not auto-installed. If capabilities are missing, Aleph builds a provenance-rich evidence map with host tools or emits structured blockers, caps assurance at `limited`, and never fabricates a signed ledger. See `THIRD_PARTY_NOTICES.md` and `component-lock.json`.

Aleph pins upstream-attested D Research 3.10.0 (`254` locked runtime files) in `component-lock.json` (cross-platform file-locked multi-agent ledger `append`/`merge`/`import-payload`/`causal-export`, `ledger_shard` subagent handoff, keyless `github`/`arxiv`/`semantic-scholar`/`europepmc` + `tavily`/`serper` `--federated-profile`, EN↔VI canonical quantity grounding, general metric-context reconciliation, `gemini`/`ollama` embeddings with `lexical_fallback` warnings, macro `prepare`/`verify-research`/`verify-release` commands, and host guides). Investigative operations remain workspace-confined and pass through the same locked gateway.

Aleph **2.12.0** bundles upstream-attested D Research `3.10.0` and delivers full multi-agent + causal-research upgrades: upgrades `auto_causal_inducer.py` with structured `notes`/`causal-claims.json` ingestion, `_split_causal_chain()`, EN↔VI domain-pack ontology mapping (`--pack`), and multi-lag cross-correlation + partial-correlation confounder pruning (`--max-lag`); adds the sensitivity × uncertainty active research feedback loop (`scripts/active_research_feedback.py`, `run_pipeline.py --emit-research-feedback`) alongside E2E CSV ledger hydration in `run_pipeline.py`; adds bilingual EN/VI ontologies across all 7 domain packs, promotes `packs/climate` to `calibrated` (`30` OOS NOAA/NASA monthly hindcasts beating persistence baseline MAE), and promotes `technology`, `policy`, `geopolitics`, `healthcare`, and `history` to `validated`; and adds `antigravity` + `gemini-task` host adapters alongside expanded gateway secret allowlists (`TAVILY_API_KEY`, `SERPER_API_KEY`, `GITHUB_TOKEN`, `GEMINI_API_KEY`) — building on `2.11.0` and `2.10.0`.

Aleph **2.11.0** bundles upstream-attested D Research `3.9.0` (`249` locked runtime files) and resolves edge-case execution, roleplay, repair, and validation traps uncovered by end-to-end audits: selects valid non-zero Monte Carlo representative runs and handles 100% unresolved mass cleanly in `execution-trace.json`, stops `auto_causal_inducer.py --into-initialized` from overwriting existing simulation traces/models, includes `stochastic_shocks` cleanly in `run_sensitivity.py`, supports standalone assumption-only roleplay receipt chains in `quality.py` alongside `ALEPH_RECEIPT_KEY`/`D_RESEARCH_LEDGER_KEY` env fallback, enables ISO-8601 durations and normalized specs in `interactive_roleplay.py`, hardens `repair_model_schema.py` (reversed bounds, unprefixed gate targets, negative/string ticks, elasticity warnings), stops negated `"calibrated probability"` disclaimers from triggering false contradictions, aligns `privacy_intake` severity, and updates `SKILL.md` and references — building on `2.10.0` and `2.9.0`.

Aleph **2.10.0** hardens the numerical engine and LLM model ingestion pipeline from empirical dual-isolated benchmarks: fixes `gate_multiplier` execution-trace validation across gated causal graphs and replay verification, adds `--regenerate-trace`, `--sync-manifest-mode`, and `--forecast-steps` to `scripts/run_simulation.py`, computes per-tick Monte Carlo `trajectory_quantiles` (`p05`/`p10`/`p50`/`p90`/`p95` fan charts), supports state-dependent endogenous `stochastic_shocks` (`gate` and `hazard_driver`) with verified `computational_model` hashing, resolves zero ISO durations (`P0M`/`P0W`/`P0Y`) and `change_point` double-injection safeguards, completes `scripts/repair_model_schema.py` edge/gate/intervention/shock/missing-target repair, and ships `--from-llm-json` + `--finalize` in `scripts/run_pipeline.py` — building on `2.9.0`'s D Research `3.8.0` bundle, equilibrium `retention_mode: "baseline"`, node `inertia`, and calibrated `packs/economics`.

External-CLI profiles describe version probes, bootstrap instructions, capability boundaries, isolation requirements, and receipt expectations. Installing one does not create subagents, tool isolation, or orchestration by itself; the selected host or wrapper must implement and attest those controls.

## Workflow lifecycle

| Phase | What happens | Main artifacts |
|---|---|---|
| 0. Frame | Define the change point, observation cutoff, horizon, geography, domains, and inferred temporal mode. | `simulation-manifest.json` |
| 1. Research | Build the baseline, source map, evidence map, contradiction notes, and uncertainty register. | `evidence-map.csv` |
| 2. Construct | Create entity, event, factor, context, indicator, claim, source, and actor nodes. | `timeline-node.json`, `actor-dossier.json` |
| 3. Link | Admit only causal edges with a concrete mechanism, lag, context modifier, evidence, strength, and confidence. | `causal-edge.json` |
| 4. Propagate | Trace lagged/contextual effects, bounded feedback, nonlinear transforms, `deviation`/`log_ratio` edge inputs, timestep-invariant stock decay (`per_day`/`per_tick`), and rate/impulse flow integration under formula 2.2 (with `2.0`/`2.1` replay). | `execution-trace.json`, `propagation-trace.jsonl` |
| 5. Branch | Produce distinct timelines using relative weights unless calibration gates authorize probability. | `branch-ledger.json` |
| 6. Human decisions | Keep evidence/mixed research separate from simulated hypotheses; assumption-only actors skip research. | `human-track-ledger.jsonl` |
| 7. Report and audit | Render a professional scenario report and validate readiness before delivery. | `validation-report.json`, final Markdown report |

## Core capabilities

1. **Retrospective counterfactuals** — simulate how a historical divergence could change a later historical state.
2. **Prospective interventions** — treat the current baseline as fixed and project future outcomes from a new intervention.
3. **Hybrid projections** — carry a past divergence into an alternate present, then branch into future scenarios.
4. **Adaptive depth** — expand research and validation according to scenario complexity rather than fixed speed profiles.
5. **Mechanism-first causality** — reject edges that lack a plausible transmission channel, lag, context, and evidence.
6. **Human-node discipline** — declare `actor_basis`, separate evidence from invention, and label all roleplay as simulation.
7. **Future monitoring** — attach leading indicators and disconfirming conditions to prospective branches.
8. **Professional reporting** — report likelihood mode, evidence quality, causal architecture, sensitivity, unresolved mass, limitations, and audit receipts.
9. **Portable validation** — enforce referential integrity across evidence, nodes, edges, actors, branches, traces, and reports.

## Repository layout

```text
aleph-skill/
  SKILL.md                  # agent entry point
  AGENTS.md                 # concise agent-framework instructions
  README.md                 # public overview
  README.vi.md              # Vietnamese overview
  LICENSE                   # CC BY-NC 4.0
  THIRD_PARTY_NOTICES.md    # bundled-component attribution
  agents/openai.yaml        # Codex UI metadata
  adapters/                 # runtime-specific notes
  component-lock.json       # D Research identity, recipe, and content lock
  components/d-research/    # locked internal D Research component
  examples/                 # forward-test prompts and example artifacts
  references/               # workflow, safety, causal, reporting, and research guides
  scripts/                  # stdlib-first validation and rendering helpers
  templates/                # JSON/CSV/JSONL artifact starters
  package.json              # local verification scripts
  pyproject.toml            # Python project metadata
```

## Install

Clone the repository:

```powershell
git clone https://github.com/d-init-d/aleph-skill.git
$env:ALEPH_SKILL_ROOT = (Resolve-Path ".\aleph-skill").Path
```

For POSIX shells, set the same absolute convention with `export ALEPH_SKILL_ROOT="$(cd aleph-skill && pwd)"`. Native hosts resolve the directory containing `SKILL.md`; project adapters normally resolve `<project>/.aleph/core/aleph-skill`. Aleph helpers never depend on the process working directory.

Dry-run adapter installation:

```powershell
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target codex --scope user --dry-run
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target claude-code --scope user --dry-run
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target opencode --scope user --dry-run
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target agents --scope user --dry-run
```

Gemini CLI uses its native Agent Skills directories:

```powershell
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target gemini-cli --scope user --copy
```

Native skill targets install the verified package in their declared skill directory. Continue and external-CLI adapters are project-scoped: their installer copies the selected rule/profile and the same verified core to `.aleph/core/aleph-skill`, then writes one combined receipt. External profiles remain adapter contracts rather than turnkey orchestration.

```powershell
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target cursor --scope project --project-dir <project> --copy --receipt <project>\.aleph\install-receipt.json
python "$env:ALEPH_SKILL_ROOT\scripts\install_adapters.py" --target grok-build --scope project --project-dir <project> --copy --receipt <project>\.aleph\install-receipt.json
```

Supported install locations:

| Runtime | User / global path | Project path |
|---|---|---|
| Codex | `~/.agents/skills/aleph-skill` | `.agents/skills/aleph-skill` |
| Claude Code | `~/.claude/skills/aleph-skill` | `.claude/skills/aleph-skill` |
| OpenCode | `~/.config/opencode/skills/aleph-skill` | `.opencode/skills/aleph-skill` |
| Gemini CLI | `~/.gemini/skills/aleph-skill` | `.gemini/skills/aleph-skill` |
| GitHub Copilot CLI / VS Code | `~/.copilot/skills/aleph-skill` | `.github/skills/aleph-skill` |
| Cline | `~/.cline/skills/aleph-skill` | `.cline/skills/aleph-skill` |
| Roo Code | `~/.roo/skills/aleph-skill` | `.roo/skills/aleph-skill` |
| Cursor | `~/.cursor/skills/aleph-skill` | `.cursor/skills/aleph-skill` |
| Windsurf | `~/.codeium/windsurf/skills/aleph-skill` | `.windsurf/skills/aleph-skill` |
| JetBrains AI Assistant | IDE-managed, product/OS-specific | `.agents/skills/aleph-skill` |
| Continue | none | `.continue/rules/aleph.md` plus `.aleph/core/aleph-skill` |
| Generic Agent Skills | `~/.agents/skills/aleph-skill` | `.agents/skills/aleph-skill` |
| Grok Build / Aider / generic CLI | none | `.aleph/profiles/<target>.json` plus `.aleph/core/aleph-skill` |

## Verification

When upgrading an existing 2.0.0 workspace, keep an untouched backup and run draft validation first. Aleph 2.11.0 keeps `schema_version: 2.0.0` as the write default, offers schema `2.1.0` as an explicit sibling-only upgrade, writes `formula_version: 2.2.0` for new numerical workspaces, and can still replay formula `2.1.0` and `2.0.0` artifacts bit-for-bit. Version-bound numerical, component, likelihood, provenance, research-import, and sealed-roleplay receipts may require regeneration before final validation succeeds. For a workspace that still stores an absolute D Research path, run `python3 "<ALEPH_SKILL_ROOT>/scripts/migrate_workspace.py" --source <workspace> --bind-bundled-d-research --check`, inspect the byte-equivalence report, then repeat without `--check`. Do not use the 1.x schema migrator or hand-edit hashes or formula identifiers.

Run the local release gate:

```powershell
python "$env:ALEPH_SKILL_ROOT\scripts\validate_skill_package.py" "$env:ALEPH_SKILL_ROOT"
python "$env:ALEPH_SKILL_ROOT\scripts\validate_simulation_artifacts.py" --examples
python "$env:ALEPH_SKILL_ROOT\scripts\preflight.py" --json
npm --prefix "$env:ALEPH_SKILL_ROOT" run self-test
```

Maintainers can then build the deterministic, distribution-manifest-exact release assets:

```powershell
npm --prefix "$env:ALEPH_SKILL_ROOT" run release:build
```

For a completed simulation workspace:

```powershell
python "$env:ALEPH_SKILL_ROOT\scripts\validate_simulation_artifacts.py" --workspace <run-dir> --mode draft --write-report
python "$env:ALEPH_SKILL_ROOT\scripts\render_simulation_report.py" --workspace <run-dir>
python "$env:ALEPH_SKILL_ROOT\scripts\validate_simulation_artifacts.py" --workspace <run-dir> --mode final --require-report --write-report
python "$env:ALEPH_SKILL_ROOT\scripts\evaluate_simulation_quality.py" --workspace <run-dir> --threshold 90 --enforce
```

## Example prompt

```text
Use $aleph-skill to simulate an oil price +40% shock, with both the observation cutoff and shock start set to 2026-06-01.
Focus on inflation, central-bank reaction, growth, shipping, and emerging markets over 24 months.
Use the bundled D Research component through Aleph's gateway, falling back to limited host-native evidence only when the gateway reports a missing capability; keep sourced actor dossiers separate from simulated decisions,
and produce at least three branches with relative weights, indicators, contradictions, and uncertainty warnings.
```

## Creative simulation freedom

Aleph imposes no additional content restrictions of its own. Mandatory host, system, and developer policy and applicable law always take precedence. Within that scope, Aleph runs the requested scenario to the maximum permitted extent and does not require it to be historical, fictional, anonymous, nonviolent, nonpolitical, nonreligious, or supported by evidence. Unsupported details are labeled `assumption`, `simulation`, or `counterfactual` rather than presented as observed facts.

A restriction that comes from mandatory host, system, or developer policy or from law must be attributed to that source, never described as an Aleph content rule.

## License

Source-available for non-commercial use under the [Creative Commons Attribution-NonCommercial 4.0 International License](https://creativecommons.org/licenses/by-nc/4.0/).

SPDX-License-Identifier: `CC-BY-NC-4.0`
