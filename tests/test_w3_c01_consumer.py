"""C01 W3 consumer tests: actual bundled verifier, synthetic capture, no network."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from aleph.auto_causal import propose_model  # noqa: E402
from aleph.grounding_import import _rel, grounding_source_root  # noqa: E402
from aleph.import_ledger import (  # noqa: E402
    D_RESEARCH_SIGNATURE_VERSION,
    FIELDS_LEGACY,
    FIELDS_V3_1,
    canonicalise_d_research_csv,
    import_d_research_ledger,
)
from aleph.quality import _d_research_verified  # noqa: E402

KEY = b"synthetic-w3-test-only"
URL = "https://example.invalid/c01"
CLAIM = "The production server is secure."
SOURCE = b"The production server is secure. The staging server is not secure."


def H(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


HAS_C01 = "def verify_grounding_bindings_sidecar(" in (
    ROOT / "components/d-research/scripts/execution_evidence.py").read_text(encoding="utf-8")


def write_json(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def make_source(root: Path, *, bound=True, legacy=False, duplicate=False):
    root.mkdir()
    ledger = root / "evidence-ledger.csv"
    row = {key: "" for key in FIELDS_V3_1}
    row.update(claim_id="C001", claim=CLAIM, sub_question="Q1", source_title="Synthetic",
               source_url=URL, source_type="code", date_published="2026-01-01",
               date_accessed="2026-01-02", access_method="api_fetch", evidence=CLAIM,
               quote_or_anchor=CLAIM, contradiction="none", confidence="high", content_hash=H(SOURCE),
               snapshot_status="intact", verifiability="archive_snapshot", license_spdx="CC0-1.0",
               robots_status="not_checked", prov_activity_id="activity:1", record_type="claim")
    fields = FIELDS_LEGACY if legacy else FIELDS_V3_1
    with ledger.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerow(row)
        if duplicate:
            writer.writerow({**row, "claim_id": "evidence:C001"})
    canonical, _, _, issues = canonicalise_d_research_csv(ledger.read_bytes())
    assert not issues and canonical is not None
    signature = hmac.new(KEY, canonical, hashlib.sha256).hexdigest()
    (root / "evidence-ledger.csv.hmac").write_text(f"{D_RESEARCH_SIGNATURE_VERSION} {signature}\n")
    if bound:
        (root / "evidence").mkdir()
        (root / "evidence/C001.txt").write_bytes(SOURCE)
        write_json(root / "activity-log.json", [{
            "activity_id": "activity:1", "branch_id": "documentary", "question_ids": ["Q1"],
            "outcome": "success", "started_at": "2026-01-02T00:00:00Z",
            "finished_at": "2026-01-02T00:00:01Z", "final_url": URL,
            "output_capture_ids": ["capture:1"], "action_type": "api_fetch",
        }])
        write_json(root / "capture-records.json", [{
            "capture_id": "capture:1", "source_id": "source:1", "activity_id": "activity:1",
            "branch_id": "documentary", "source_url": URL, "raw_text_ref": "evidence/C001.txt",
            "bytes_hash": H(SOURCE), "byte_length": len(SOURCE),
        }])
        write_json(root / "grounding-bindings.json", {
            "contract_version": "d-research.grounding-bindings/v1",
            "verifier_version": "d-research.grounding-bindings/v1+3.11.0-rc.1",
            "generated_at": "2026-01-02T00:00:02Z",
            "ledger": {"path": ledger.name, "sha256": H(ledger.read_bytes())},
            "bindings": [{"binding_id": "gb:C001", "claim_id": "C001",
                "capture_id": "capture:1", "source_id": "source:1", "activity_id": "activity:1",
                "source_url": URL, "snapshot_path": "evidence/C001.txt",
                "snapshot_sha256": H(SOURCE), "byte_length": len(SOURCE),
                "integrity_status": "verified", "support_status": "supports", "reason_codes": []}],
        })
    return ledger


def run_import(ledger, out):
    # Explicit synthetic HMAC key; never a real account credential.
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "import_research_ledger.py"), "--ledger", str(ledger),
         "--workspace", str(out), "--out", str(out / "evidence-map.csv"), "--json"],
        env={**os.environ, "D_RESEARCH_LEDGER_KEY": KEY.decode(), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, check=False,
    )


def manifest():
    return {"execution": {"d_research": {"invoked": True, "status": "imported",
        "package_major": 3, "ledger_ref": "evidence-map.csv.source.csv"}},
        "artifact_paths": {"research_import_receipt": "evidence-map.csv.import-receipt.json",
                           "evidence_map": "evidence-map.csv", "evidence_provenance": "evidence-provenance.json"}}


class C01ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.out = self.root / "out"
        self.out.mkdir()

    def test_source_path_spelling_normalizes_but_retains_containment(self):
        ledger = make_source(self.root / "src")
        # On native macOS or Windows the temporary-directory spelling may
        # differ from resolve() (system root aliases or Windows short names).
        root = grounding_source_root(ledger, None)
        self.assertEqual(_rel(root, ledger), ledger.name)
        self.assertEqual(_rel(root, ledger.resolve()), ledger.name)
        outside = self.root / "outside.csv"
        outside.write_bytes(ledger.read_bytes())
        with self.assertRaisesRegex(ValueError, "outside grounding workspace"):
            _rel(root, outside)
        with self.assertRaisesRegex(ValueError, "parent traversal"):
            _rel(root, ledger.parent / "evidence" / ".." / ledger.name)

    def test_source_file_symlink_inside_workspace_is_rejected(self):
        ledger = make_source(self.root / "src")
        link = ledger.parent / "alias.csv"
        try:
            link.symlink_to(ledger)
        except OSError as exc:
            self.skipTest(str(exc))
        root = grounding_source_root(ledger, None)
        with self.assertRaisesRegex(ValueError, "symlink/reparse point"):
            _rel(root, link)

    def test_canonical_alias_duplicate_fail_before_outputs(self):
        ledger = make_source(self.root / "src", bound=False, duplicate=True)
        result = import_d_research_ledger(ledger, hmac_key=KEY)
        self.assertFalse(result["ok"])
        self.assertIn("LEDGER_DUPLICATE", [i["code"] for i in result["issues"]])
        self.assertFalse(result["evidence_rows"])
        p = run_import(ledger, self.out)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(list(self.out.iterdir()), [])
        with self.assertRaises(ValueError):
            propose_model(ledger)

    def test_legacy_hmac_is_readable_not_verified(self):
        ledger = make_source(self.root / "src", bound=False, legacy=True)
        p = run_import(ledger, self.out)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        receipt = json.loads((self.out / "evidence-map.csv.import-receipt.json").read_text())
        self.assertTrue(receipt["hmac_verified"])
        pro = json.loads((self.out / "evidence-provenance.json").read_text())
        self.assertEqual(pro["status"], "legacy_unverified")
        self.assertFalse(_d_research_verified(self.out, manifest(), hmac_key=KEY))
        self.assertEqual(pro["claim_mappings"], [{"claim_id":"C001", "evidence_id":"evidence:C001", "binding_id":None}])

    @unittest.skipUnless(HAS_C01, "requires integrated pinned D C01 verifier")
    def test_verified_portable_replay_and_tamper(self):
        ledger = make_source(self.root / "src")
        p = run_import(ledger, self.out)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        pro = json.loads((self.out / "evidence-provenance.json").read_text())
        self.assertEqual(pro["status"], "verified")
        self.assertEqual(pro["claim_mappings"], [{"claim_id":"C001", "evidence_id":"evidence:C001", "binding_id":"gb:C001"}])
        evidence = list(csv.DictReader(io.StringIO((self.out / "evidence-map.csv").read_text())))
        self.assertEqual((evidence[0]["evidence_id"], evidence[0]["claim"], evidence[0]["quote_or_value"]),
                         ("evidence:C001", CLAIM, CLAIM))
        receipt = json.loads((self.out / "evidence-map.csv.import-receipt.json").read_text())
        from aleph.component_registry import COMPONENT_URI, resolve_component
        resolution = resolve_component(COMPONENT_URI, skill_root=ROOT, require_verified=True)
        self.assertEqual(receipt["component_binding"], resolution.binding())
        self.assertEqual(resolution.provenance_mode, "upstream_release")
        self.assertEqual(receipt["component_binding"]["upstream_tag"], "v3.11.0")
        self.assertEqual(receipt["component_binding"]["upstream_commit"],
                         "47265c19e8d62040ec6b3f63337eca6cda8fd888")
        self.assertTrue(_d_research_verified(self.out, manifest(), hmac_key=KEY))
        target = self.out / "research-grounding-source/evidence/C001.txt"
        target.write_bytes(b"tampered")
        self.assertFalse(_d_research_verified(self.out, manifest(), hmac_key=KEY))

    def test_malformed_declared_sidecar_no_outputs(self):
        ledger = make_source(self.root / "src")
        sidecar = ledger.parent / "grounding-bindings.json"
        body = json.loads(sidecar.read_text())
        body["ledger"]["sha256"] = "sha256:" + "0"*64
        write_json(sidecar, body)
        p = run_import(ledger, self.out)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("C01_GROUNDING", p.stdout)
        self.assertEqual(list(self.out.iterdir()), [])
        p = subprocess.run([sys.executable, str(SCRIPTS/"run_pipeline.py"), "--ledger", str(ledger),
                           "--workspace", str(self.out)],
                           env={**os.environ, "D_RESEARCH_LEDGER_KEY":KEY.decode(), "PYTHONDONTWRITEBYTECODE":"1"},
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(list(self.out.iterdir()), [])

    @unittest.skipUnless(HAS_C01, "requires integrated pinned D C01 verifier")
    def test_forged_support_rejected_by_real_verifier(self):
        ledger = make_source(self.root / "src")
        sidecar = ledger.parent / "grounding-bindings.json"
        body = json.loads(sidecar.read_text())
        body["bindings"][0]["capture_id"] = "capture:fake"
        write_json(sidecar, body)
        p = run_import(ledger, self.out)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("strict re-verification failed", p.stdout)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_snapshot_symlink_rejected(self):
        ledger = make_source(self.root / "src")
        outside = self.root / "outside.txt"
        outside.write_bytes(SOURCE)
        snapshot = ledger.parent / "evidence/C001.txt"
        snapshot.unlink()
        try:
            snapshot.symlink_to(outside)
        except OSError as exc:
            self.skipTest(str(exc))
        p = run_import(ledger, self.out)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
