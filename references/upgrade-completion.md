# Upgrade workflow contract

Version 2.13.0 bundles D Research 3.11.0 (`upstream_release`, 258 locked runtime files), derived from the signed tag and independently verified source archive. The earlier release record below is historical. Claim-level grounding, explicit assumption handling and limited offline assurance reinforce the evidence-to-model contract.

This `2.12.0` release builds on `2.11.0`, `2.10.0`, `2.9.0`, and `formula_version: "2.2.0"`, bundling upstream-attested D Research `3.10.0` (`upstream_release` runtime profile, `254` locked files) alongside multi-clause & pack-aware causal induction (`--pack`, `--max-lag`, partial-correlation confounder pruning), sensitivity × uncertainty active research feedback (`active_research_feedback.py`, `run_pipeline.py --emit-research-feedback`), bilingual EN/VI ontologies across all 7 packs (`climate` calibrated over 30 OOS NOAA/NASA hindcasts; 5 packs validated), and `antigravity` + `gemini-task` host adapters.

Development snapshots can still use `provenance.mode = local_candidate`.
That policy verifies artifact/recipe/snapshot integrity without asserting an
upstream release. `--require-upstream` refuses such local snapshots.

## Evidence to model

`auto_causal_inducer.py propose` creates a bilingual heuristic proposal. A causal
verb is a discovery hint, not proof of causation. Missing node measurements,
units, stock retention, mechanisms, lags and effect sizes stay unknown/gaps.
Evidence confidence is separate from effect strength. Do not infer a shared
baseline for both endpoints from one number in a claim.

JSON evidence rows may supply `node_measurements`, keyed by exact node name or
node ID. Each measurement has `baseline`, `unit`, `time`, and, for stocks,
`retention`. Supply actual per-node observations, with traceable source anchors.
CSV ledgers without these fields intentionally require a reviewed enrichment.

`review` without decisions is deterministic screening, with reviewer identity
`deterministic:causal-screening`. It cannot approve execution. Complete explicit
review requires `--reviewer human:<id>` or `agent:<id>` and `--decisions` containing
`node_decisions` and `edge_decisions` for every candidate, each with a decision
and rationale. Revise and rehash the proposal when new evidence resolves gaps;
do not remove gaps merely to obtain approval. Optional reviewed `interventions`
are an explicit array in the decisions artifact, never copied from templates.

`admit`/`apply` requires a fresh or empty target by default, or `--into-initialized` to merge cleanly into a newly initialized empty draft workspace while preserving its manifest metadata and `artifact_paths`. Partial review writes only candidate artifacts, proposal/review and assumptions; it creates no executable nodes/model/run. A ready export verifies the numerical model; the normal Aleph research workflow must still supply evidence mapping, research receipts and all final scenario artifacts before full final-workspace validation. Approved inputs must have complete parameters and substantive mechanisms. The standard disk compiler, run CLI and replay CLI must agree before a single directory rename publishes the complete workspace. Existing traces, models or unrelated files (and any pre-existing simulation data under `--into-initialized`) are refused regardless of their content.

## Simulation and roleplay

`linear_auto` can solve eligible nonsingular linear instantaneous components.
It does not guarantee dynamic stability or repair nonlinear/nonconvergent
models. Numerical errors remain errors; no hidden delay or edge pruning occurs.

Interactive roleplay binds model, engine config and spec before packet issuance
or execution. Replay checks commits, allowlists, actor/round identities, derives
interventions from declared actions, recomputes state/payoffs and checks final
receipt summaries. Empty visibility exposes no state. Hashes detect divergence;
they do not authenticate a malicious writer who can replace all artifacts.
The host remains responsible for sealed offline actors and existing human-track
research receipts. No simulation output becomes empirical evidence.

## Verification

Run from the skill root:

```bash
python3 -m unittest discover -s tests -p test_upgrade_completion.py -v
python3 scripts/lock_bundled_component.py
python3 scripts/acceptance.py
python3 scripts/release_gate.py
```

The release notes record compatibility, verification commands and operating
limits. Inspect the tagged CI and release workflow results before adoption.
