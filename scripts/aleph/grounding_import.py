"""C01 import bridge. The bundled D Research verifier is the trust boundary.

No claim of relevance or upstream attestation follows from a verified binding.
The portable projection keeps the original D ledger and evidence bytes so later
quality evaluation can re-run the same verifier, rather than trusting a receipt.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import types
from pathlib import Path, PurePosixPath
from typing import Any

from .component_registry import COMPONENT_URI, resolve_component
from .io import DEFAULT_MAX_FILE_BYTES, write_bytes_atomic
from .paths import (
    path_contains_link_or_reparse,
    resolve_in_workspace,
    validate_relative_artifact_path,
)

CONTRACT = "d-research.grounding-bindings/v1"
ARTIFACT = "aleph.evidence-provenance/v1"
VERIFIER_VERSION = "d-research.grounding-bindings/v1+3.11.0-rc.1"
SUPPORTED_VERIFIERS = (VERIFIER_VERSION, "d-research.grounding-bindings/v1+3.10.0")
MAX_PROJECTION_BYTES = 250 * 1024 * 1024
_MODULE_LOCK = threading.RLock()


def canonical_evidence_id(claim_id: str) -> str:
    return claim_id if claim_id.startswith("evidence:") else f"evidence:{claim_id}"


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _rel(root: Path, path: Path) -> str:
    # Check the original path before canonicalization: resolving an artifact
    # must never hide a symlink/reparse point or parent traversal. Ordinary OS
    # spelling aliases (macOS /var, Windows short names) can differ from the
    # canonical grounding root even when they identify the same real file.
    if ".." in path.parts:
        raise ValueError("C01 source contains parent traversal")
    if path_contains_link_or_reparse(path):
        raise ValueError("C01 source contains a symlink/reparse point")
    try:
        relative = path.resolve(strict=True).relative_to(root.resolve(strict=True)).as_posix()
    except (OSError, ValueError) as exc:
        raise ValueError("C01 source is outside grounding workspace") from exc
    # Keep the existing relative artifact contract after path normalization.
    if validate_relative_artifact_path(relative) or "\\" in relative:
        raise ValueError("invalid C01 source relative path")
    return relative


def _checked(root: Path, rel: str) -> Path:
    if not isinstance(rel, str) or validate_relative_artifact_path(rel) or "\\" in rel:
        raise ValueError(f"invalid C01 relative path: {rel!r}")
    path, issues = resolve_in_workspace(root, rel, must_exist=True, require_file=True)
    if path is None or issues or path_contains_link_or_reparse(root / rel):
        raise ValueError(f"unavailable/unsafe C01 artifact: {rel!r}")
    return path


def _read(root: Path, rel: str) -> bytes:
    path = _checked(root, rel)
    if path.stat().st_size > DEFAULT_MAX_FILE_BYTES:
        raise ValueError(f"C01 artifact exceeds resource limit: {rel}")
    return path.read_bytes()


def _verify_live(root: Path, sidecar: Path, ledger: Path) -> list[str]:
    """Invoke only the locked bundled D executable code, never input-provided code."""
    skill_root = Path(__file__).resolve().parents[2]
    resolution = resolve_component(COMPONENT_URI, skill_root=skill_root, require_verified=True)
    scripts = Path(resolution.root) / "scripts"
    expected = {name: scripts / f"{name}.py" for name in ("execution_evidence", "source_grounding")}
    if not all(path.is_file() for path in expected.values()):
        return ["bundled D runtime lacks C01 verifier"]
    # Compile the exact lock-bound source bytes (never an import cache or
    # pyc). D's two modules import each other by their existing module names.
    lock_bytes = (skill_root / "component-lock.json").read_bytes()
    if _digest(lock_bytes) != resolution.component_lock_sha256:
        return ["component lock changed during C01 verification"]
    locked = {f["path"]: f["sha256"] for f in json.loads(lock_bytes)["components"]["d-research"]["files"]}
    payloads = {name: path.read_bytes() for name, path in expected.items()}
    if any(_digest(payloads[name]) != locked.get(f"scripts/{name}.py") for name in expected):
        return ["C01 verifier source changed after lock verification"]
    with _MODULE_LOCK:
        prior = {name: sys.modules.get(name) for name in expected}
        try:
            for name, path in expected.items():
                module = types.ModuleType(name)
                module.__file__ = str(path)
                sys.modules[name] = module
                exec(compile(payloads[name], str(path), "exec"), module.__dict__)
            verifier = getattr(sys.modules["execution_evidence"], "verify_grounding_bindings_sidecar", None)
            if not callable(verifier):
                return ["bundled D runtime lacks C01 verifier"]
            errors = verifier(root, sidecar, ledger, strict=True)
            if not isinstance(errors, list) or not all(isinstance(item, str) for item in errors):
                return ["C01 verifier returned an invalid result"]
            return errors
        finally:
            for name, value in prior.items():
                if value is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = value


def _claim_mapping(imported: dict[str, Any]) -> list[dict[str, Any]]:
    evidence = {str(row["evidence_id"]) for row in imported.get("evidence_rows", [])}
    mapped = []
    for source in imported.get("source_provenance", []):
        cid = source["claim_id"]
        eid = canonical_evidence_id(cid)
        if source["record_type"] == "claim" and eid in evidence:
            mapped.append({"claim_id": cid, "evidence_id": eid, "binding_id": None})
    if {row["evidence_id"] for row in mapped} != evidence or len(mapped) != len(evidence):
        raise ValueError("C01 claim-to-evidence mapping not one-to-one")
    return mapped


def grounding_source_root(ledger: Path, workspace: Path | None) -> Path:
    root = (workspace if workspace is not None else ledger.absolute().parent)
    if ".." in root.parts or not root.is_dir() or path_contains_link_or_reparse(root):
        raise ValueError("unsafe C01 grounding workspace")
    return root.resolve()


def prepare_grounding(
    ledger: Path, imported: dict[str, Any], *,
    workspace: Path | None = None, sidecar: Path | None = None,
) -> dict[str, Any]:
    root = grounding_source_root(ledger, workspace)
    candidate = sidecar if sidecar is not None else root / "grounding-bindings.json"
    exists = os.path.lexists(candidate)
    mapping = _claim_mapping(imported)
    artifact: dict[str, Any] = {
        "contract_version": ARTIFACT,
        "status": "legacy_unverified",
        "ledger_sha256": "sha256:" + imported["raw_sha256"],
        "grounding_sha256": None,
        "ledger_path": None,
        "grounding_path": None,
        "verifier_version": None,
        "claim_mappings": mapping,
        "source_files": [],
    }
    if not exists:
        if sidecar is not None:
            raise ValueError("explicit C01 grounding sidecar not found")
        return artifact

    ledger_rel, sidecar_rel = _rel(root, ledger), _rel(root, candidate)
    if ledger_rel == sidecar_rel:
        raise ValueError("C01 grounding sidecar aliases ledger")
    data_files: dict[str, bytes] = {}
    def collect(rel: str) -> bytes:
        if rel not in data_files:
            data_files[rel] = _read(root, rel)
            if sum(map(len, data_files.values())) > MAX_PROJECTION_BYTES:
                raise ValueError("C01 source projection exceeds resource limit")
        return data_files[rel]
    if _digest(collect(ledger_rel)) != artifact["ledger_sha256"]:
        raise ValueError("C01 ledger changed during import")
    body = collect(sidecar_rel)
    doc = json.loads(body)
    if (
        not isinstance(doc, dict) or doc.get("contract_version") != CONTRACT
        or doc.get("verifier_version") not in SUPPORTED_VERIFIERS
        or doc.get("ledger") != {"path": ledger_rel, "sha256": artifact["ledger_sha256"]}
        or not isinstance(doc.get("bindings"), list)
    ):
        raise ValueError("invalid C01 sidecar identity, version, or ledger digest")
    # Preflight all discovered manifests before D's loader sees them. Preserve
    # their relative layout and capture references exactly for later replay.
    for pattern in ("activity-log.json", "capture-records.json"):
        for path in sorted(root.rglob(pattern)):
            # Ignore the previous sealed projection when reimporting into the
            # original workspace? No: the D verifier itself discovers all
            # matching manifests, so ambiguity must fail rather than be hidden.
            rel = _rel(root, path)
            raw = collect(rel)
            records = json.loads(raw)
            if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
                raise ValueError("malformed C01 execution manifest")
            if pattern == "capture-records.json":
                for record in records:
                    ref = record.get("raw_text_ref")
                    if not isinstance(ref, str) or validate_relative_artifact_path(ref) or "\\" in ref:
                        raise ValueError("invalid C01 capture reference")
                    collect((PurePosixPath(rel).parent / ref).as_posix())
    bindings: dict[str, dict[str, Any]] = {}
    bids: set[str] = set()
    for b in doc["bindings"]:
        if not isinstance(b, dict):
            raise ValueError("invalid C01 binding")
        cid, bid = b.get("claim_id"), b.get("binding_id")
        if not isinstance(cid, str) or not cid or not isinstance(bid, str) or not bid or cid in bindings or bid in bids:
            raise ValueError("duplicate or missing C01 binding identity")
        if b.get("integrity_status") != "verified" or b.get("support_status") != "supports":
            raise ValueError("C01 binding is not verified and supported")
        snap = b.get("snapshot_path")
        if not isinstance(snap, str):
            raise ValueError("C01 binding snapshot path missing")
        payload = collect(snap)
        if _digest(payload) != b.get("snapshot_sha256") or len(payload) != b.get("byte_length"):
            raise ValueError("C01 binding snapshot digest/length mismatch")
        bindings[cid] = b
        bids.add(bid)
    if not mapping or {row["claim_id"] for row in mapping} != set(bindings):
        raise ValueError("C01 bindings must cover exactly the imported claim rows")
    errors = _verify_live(root, _checked(root, sidecar_rel), _checked(root, ledger_rel))
    if errors:
        raise ValueError("C01 strict re-verification failed: " + "; ".join(errors))
    # Do not persist a newer file read after a successful verification.
    if any(_read(root, rel) != payload for rel, payload in data_files.items()):
        raise ValueError("C01 source changed during verification")
    for row in mapping:
        row["binding_id"] = bindings[row["claim_id"]]["binding_id"]
    artifact.update(status="verified", grounding_sha256=_digest(body),
                    ledger_path=ledger_rel, grounding_path=sidecar_rel,
                    verifier_version=doc["verifier_version"],
                    source_files=[{"path": rel, "sha256": _digest(data)} for rel, data in sorted(data_files.items())])
    return artifact


def materialize_grounding(root: Path, projection: Path, artifact: dict[str, Any]) -> None:
    """Preserve only verified files; validate all inputs/targets before writing."""
    if artifact.get("status") != "verified":
        return
    if projection.exists() or os.path.lexists(projection):
        raise ValueError("C01 projection already exists; use a fresh output workspace")
    contents = {}
    for item in artifact["source_files"]:
        rel = item["path"]
        payload = _read(root, rel)
        if _digest(payload) != item["sha256"]:
            raise ValueError("C01 source changed before preservation")
        contents[rel] = payload
    for rel, payload in contents.items():
        write_bytes_atomic(projection / rel, payload)
