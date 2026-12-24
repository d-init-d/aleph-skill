from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from aleph import EXIT_OK, EXIT_SECURITY, EXIT_SEMANTIC
from aleph.discovery import discover_d_research
from aleph.grounding_import import grounding_source_root, materialize_grounding
from aleph.import_ledger import (
    build_import_audit_artifact,
    import_d_research_ledger,
    render_evidence_csv,
)
from aleph.io import canonical_hash, write_bytes_atomic, write_json_atomic, write_text_atomic
from aleph.paths import path_contains_link_or_reparse


def _paths_alias(left: Path, right: Path) -> bool:
    left_resolved = left.resolve(strict=False)
    right_resolved = right.resolve(strict=False)
    if left_resolved == right_resolved:
        return True
    if left.exists() and right.exists():
        try:
            return os.path.samefile(left, right)
        except OSError:
            return False
    return False


def _portable_ref(path: Path, workspace: Path) -> str:
    resolved = path.resolve(strict=False)
    try:
        return resolved.relative_to(workspace.resolve()).as_posix()
    except ValueError as exc:
        raise ValueError(f"receipt artifact is outside workspace: {resolved}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Import verified D Research ledger into Aleph evidence map.")
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--hmac", help="HMAC sidecar path")
    parser.add_argument("--hmac-key-env", default="D_RESEARCH_LEDGER_KEY")
    parser.add_argument("--major", type=int, default=3)
    parser.add_argument("--d-research", help="D Research skill directory to bind into the import receipt")
    parser.add_argument("--out", help="Write evidence CSV")
    parser.add_argument("--raw-out", help="Preserve the original ledger at this path (default: <out>.source.csv)")
    parser.add_argument("--receipt-out", help="Write the cryptographic import receipt JSON")
    parser.add_argument(
        "--audit-out",
        help=(
            "Write the audit-stream artifact (lead/process/blocker partitions plus "
            "full per-row source provenance) (default: <out>.audit.json)"
        ),
    )
    parser.add_argument("--workspace", help="Workspace root for portable receipt references (default: output parent)")
    parser.add_argument("--grounding-workspace", help="Original D Research workspace (default: ledger parent)")
    parser.add_argument("--grounding-bindings", help="Explicit C01 sidecar (default: grounding-bindings.json in source workspace)")
    parser.add_argument("--provenance-out", help="Evidence provenance JSON (default: evidence-provenance.json beside --out)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    key = None
    env_key = os.environ.get(args.hmac_key_env)
    if env_key:
        key = env_key.encode("utf-8")

    ledger = Path(args.ledger)
    explicit_sidecar = Path(args.hmac) if args.hmac else None
    automatic_sidecar = ledger.with_suffix(ledger.suffix + ".hmac")
    sidecar = explicit_sidecar or (automatic_sidecar if automatic_sidecar.is_file() else None)
    out = Path(args.out) if args.out else None
    raw_out = (
        Path(args.raw_out)
        if args.raw_out
        else out.with_suffix(out.suffix + ".source.csv") if out is not None else None
    )
    receipt_out = (
        Path(args.receipt_out)
        if args.receipt_out
        else out.with_suffix(out.suffix + ".import-receipt.json") if out is not None else None
    )
    audit_out = (
        Path(args.audit_out)
        if args.audit_out
        else out.with_suffix(out.suffix + ".audit.json") if out is not None else None
    )
    receipt_workspace = (
        Path(args.workspace).resolve()
        if args.workspace
        else out.parent.resolve() if out is not None else Path.cwd().resolve()
    )
    sidecar_out = raw_out.with_suffix(raw_out.suffix + ".hmac") if raw_out is not None and sidecar is not None else None
    grounding_workspace = Path(args.grounding_workspace) if args.grounding_workspace else None
    grounding_sidecar = Path(args.grounding_bindings) if args.grounding_bindings else None
    provenance_out = Path(args.provenance_out) if args.provenance_out else out.parent / "evidence-provenance.json" if out is not None else None
    sources = [ledger] + ([sidecar] if sidecar is not None else [])
    targets = [value for value in (out, raw_out, receipt_out, sidecar_out, audit_out, provenance_out) if value is not None]
    aliases: list[tuple[str, str]] = []
    for index, left in enumerate(sources + targets):
        for right in (sources + targets)[index + 1 :]:
            if _paths_alias(left, right):
                aliases.append((str(left), str(right)))
    if any(path_contains_link_or_reparse(p) for p in sources + targets):
        print(json.dumps({"ok": False, "code": "PATH_SYMLINK"}))
        raise SystemExit(EXIT_SECURITY)
    if aliases:
        print(json.dumps({"ok": False, "code": "PATH_ALIAS", "aliases": aliases}, indent=2))
        raise SystemExit(EXIT_SECURITY)
    try:
        portable_ledger_ref = _portable_ref(raw_out, receipt_workspace) if raw_out is not None else None
        portable_evidence_ref = _portable_ref(out, receipt_workspace) if out is not None else None
        portable_sidecar_ref = (
            _portable_ref(sidecar_out, receipt_workspace) if sidecar_out is not None else None
        )
        portable_audit_ref = (
            _portable_ref(audit_out, receipt_workspace) if audit_out is not None else None
        )
        if receipt_out is not None:
            _portable_ref(receipt_out, receipt_workspace)
        portable_provenance_ref = _portable_ref(provenance_out, receipt_workspace) if provenance_out is not None else None
    except ValueError as exc:
        print(json.dumps({"ok": False, "code": "PATH_ESCAPE", "error": str(exc)}, indent=2))
        raise SystemExit(EXIT_SECURITY) from exc

    result = import_d_research_ledger(
        ledger,
        hmac_sidecar=sidecar,
        hmac_key=key,
        package_major=args.major,
        grounding_workspace=grounding_workspace,
        grounding_sidecar=grounding_sidecar,
    )
    from aleph.component_registry import COMPONENT_URI, resolve_component

    allow_external = bool(args.d_research) and str(args.d_research).strip() != COMPONENT_URI
    discovery = (
        discover_d_research(explicit=args.d_research, allow_external=allow_external, require_bundled=not allow_external)
        if args.d_research
        else discover_d_research()
    )
    if args.d_research and discovery.get("status") != "available":
        result.setdefault("issues", []).extend(discovery.get("issues") or [])
        result["ok"] = False
    identity: dict[str, object] | None = None
    component_binding: dict[str, object] | None = None
    binding = discovery.get("component_binding")
    if isinstance(binding, dict):
        component_binding = binding
    discovered_path = discovery.get("resolved_path") or discovery.get("path")
    if discovery.get("status") == "available" and isinstance(discovered_path, str):
        # Portable URI for bundled; absolute only for external compatibility.
        if discovery.get("source_kind") == "bundled" or discovered_path == COMPONENT_URI:
            root_fs = discovery.get("resolved_path")
            helper = Path(str(root_fs)) / "scripts" / "evidence_ledger.py" if root_fs else None
            identity_path: object = COMPONENT_URI
        else:
            helper = Path(discovered_path) / "scripts" / "evidence_ledger.py"
            identity_path = str(Path(discovered_path).resolve())
        if helper is not None and helper.is_file():
            identity = {
                "name": discovery.get("name"),
                "package_name": discovery.get("package_name"),
                "package_version": discovery.get("package_version"),
                "package_major": discovery.get("package_major"),
                "path": identity_path,
                "ledger_helper_sha256": hashlib.sha256(helper.read_bytes()).hexdigest(),
                "identity_verified": discovery.get("identity_verified") is True,
            }
    raw_bytes = ledger.read_bytes() if result.get("ok") else b""
    if result.get("ok") and hashlib.sha256(raw_bytes).hexdigest() != result.get("raw_sha256"):
        result["ok"] = False
        result.setdefault("issues", []).append({"code": "LEDGER_TAMPER", "message": "ledger changed during import"})
    provenance = result.get("evidence_provenance")
    grounding_source_ref = None
    if result.get("ok") and isinstance(provenance, dict) and provenance.get("status") == "verified":
        # A C01 import is bound to the actual bundled D verifier, not an external
        # executable selected by the user or by the receipt.
        try:
            expected_binding = resolve_component(
                COMPONENT_URI, skill_root=Path(__file__).resolve().parents[1],
                require_verified=True,
            ).binding()
        except Exception:
            expected_binding = None
        if allow_external or component_binding is None or expected_binding != component_binding:
            result["ok"] = False
            result.setdefault("issues", []).append({"code": "C01_GROUNDING", "message": "C01 requires locked bundled component"})
        elif out is not None:
            try:
                source_root = grounding_source_root(ledger, grounding_workspace)
                source_paths = [source_root / item["path"] for item in provenance["source_files"]]
                if any(_paths_alias(src, target) for src in source_paths for target in targets):
                    raise ValueError("C01 source aliases an output")
                try:
                    grounding_source_ref = source_root.relative_to(receipt_workspace).as_posix()
                except ValueError:
                    projection = receipt_workspace / "research-grounding-source"
                    if any(target.resolve().is_relative_to(projection.resolve()) for target in targets):
                        raise ValueError("C01 projection aliases an output") from None
                    materialize_grounding(source_root, projection, provenance)
                    grounding_source_ref = _portable_ref(projection, receipt_workspace)
            except (ValueError, OSError) as exc:
                result["ok"] = False
                result.setdefault("issues", []).append({"code": "C01_GROUNDING", "message": str(exc)})
    print(json.dumps({k: v for k, v in result.items() if k != "evidence_rows" or args.json}, indent=2, default=str))
    if out is not None and raw_out is not None and receipt_out is not None and result.get("ok"):
        rows = result.get("evidence_rows") or []
        write_bytes_atomic(raw_out, raw_bytes)
        if provenance_out is not None:
            write_json_atomic(provenance_out, provenance)
        verified_sidecar = result.get("hmac_sidecar")
        if verified_sidecar and sidecar_out is not None:
            write_bytes_atomic(sidecar_out, Path(str(verified_sidecar)).read_bytes())
        write_text_atomic(out, render_evidence_csv(rows).decode("utf-8"))
        audit_sha256: str | None = None
        if audit_out is not None:
            # Leads and process/blocker rows stay in the audit stream — never
            # promoted to evidence — with every source column preserved.
            audit_artifact = build_import_audit_artifact(result)
            write_json_atomic(audit_out, audit_artifact)
            audit_sha256 = hashlib.sha256(audit_out.read_bytes()).hexdigest()
        receipt = {
            "schema_version": "2.0.0",
            "receipt_type": "d-research-import",
            "package_major": args.major,
            "mapping_contract": result.get("mapping_contract"),
            "source_contract": result.get("source_contract"),
            "ledger_ref": portable_ledger_ref,
            "evidence_map_ref": portable_evidence_ref,
            "hmac_sidecar_ref": portable_sidecar_ref,
            "raw_preserved": True,
            "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "canonical_sha256": result.get("canonical_sha256"),
            "evidence_map_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
            "hmac_sidecar_sha256": (
                hashlib.sha256(sidecar_out.read_bytes()).hexdigest() if sidecar_out is not None else None
            ),
            "hmac_verified": result.get("hmac_verified") is True,
            "audit_ref": portable_audit_ref,
            "audit_sha256": audit_sha256,
            "evidence_count": len(rows),
            "lead_count": len(result.get("lead_rows") or []),
            "audit_count": len(result.get("audit_rows") or []),
            "evidence_provenance_ref": portable_provenance_ref,
            "evidence_provenance_sha256": hashlib.sha256(provenance_out.read_bytes()).hexdigest() if provenance_out else None,
            "grounding_source_ref": grounding_source_ref,
            "d_research_identity": identity,
            "component_binding": component_binding,
        }
        receipt["receipt_hash"] = canonical_hash(receipt)
        write_json_atomic(receipt_out, receipt)
    if not result.get("ok"):
        codes = {i.get("code") for i in result.get("issues") or []}
        if codes & {"HMAC_TAMPER", "LEDGER_TAMPER", "C01_GROUNDING"}:
            raise SystemExit(EXIT_SECURITY)
        raise SystemExit(EXIT_SEMANTIC)
    raise SystemExit(EXIT_OK)


if __name__ == "__main__":
    main()
