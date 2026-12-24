# Contributing to Aleph Skill

Start with the [installation guide](README.md#install) for a full source checkout. Use a topic branch and keep each pull request focused on one scenario or one change in behavior.

## Before you share a workspace

Use the [issue templates](https://github.com/d-init-d/aleph-skill/issues/new/choose) for reproducible bugs and feature requests. Use invented actors, a minimal change point, mode, timestep and seed if applicable. Omit real dossiers, private workspaces and signing material. Follow [SECURITY.md](SECURITY.md) for sensitive reports.

## Verify a change

Use Python 3.10+ from the root of the full checkout. The following commands check the package, adapters and offline pipeline.

```bash
export ALEPH_SKILL_ROOT="$(pwd)"
python3 "$ALEPH_SKILL_ROOT/scripts/validate_skill_package.py" "$ALEPH_SKILL_ROOT"
python3 "$ALEPH_SKILL_ROOT/scripts/check_adapters.py" --json
python3 "$ALEPH_SKILL_ROOT/scripts/run_pipeline.py" --self-test
```

For changes to distributed files, regenerate the manifest **before** validating. Review the changed paths and hashes. The manifest excludes itself.

```bash
python3 scripts/validate_skill_package.py . --generate-manifest
git diff -- distribution-manifest.json
```

For a full development check use the locked environment from [CI](.github/workflows/verify.yml) with Node.js 22, Python 3.13 and uv.

```bash
uv sync --locked --all-extras --python 3.13
uv run --no-sync python scripts/release_gate.py --with-dev
```

## Review checklist

- Describe the user-visible change, commands run and any checks skipped. For a behavioral fix, include a minimal regression case and a valid control.
- Keep evidence, assumptions and simulated outcomes distinct. Preserve existing replay behavior or explain how to migrate a workspace.
- Keep bundled D Research files and their lock together. Coordinate changes to the component through its upstream release process.
- Use synthetic fixtures and label illustrative output. Never claim a live evaluation from an offline test.

Contributions use the repository's [CC BY-NC 4.0 license](LICENSE). Keep credit and [third-party notices](THIRD_PARTY_NOTICES.md) intact.
