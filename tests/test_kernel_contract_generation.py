"""Contract generation must be incremental and stale AARs must remain rejected."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kernel_capability as capability


class KernelContractGenerationTest(unittest.TestCase):
    def contract(self, digest):
        return {"schemaVersion": 1, "contractDigest": digest, "contractEpoch": digest[:16],
                "permissions": [], "permVerdict": {}, "routing": {}, "protocolNamespaces": []}

    def test_unchanged_generation_preserves_all_three_input_mtimes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(capability, "build_contract", return_value=self.contract("a" * 64)):
                paths = capability.write_contract(root)
                for path in paths:
                    os.utime(path, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
                before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
                self.assertEqual(paths, capability.write_contract(root))
                self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths})

    def test_semantic_change_regenerates_json_native_and_java_identities_together(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for digest in ("a" * 64, "b" * 64):
                with patch.object(capability, "build_contract", return_value=self.contract(digest)):
                    paths = capability.write_contract(root)
                self.assertEqual(3, len(paths))
                self.assertEqual(digest, json.loads((root / capability.CONTRACT_JSON).read_text())["contractDigest"])
                self.assertIn(digest, (root / capability.CONTRACT_HEADER).read_text())
                self.assertIn(digest, (root / capability.CONTRACT_JAVA).read_text())
            self.assertEqual(set(paths), {path.resolve() for path in root.rglob("*") if path.is_file()})

    def test_failed_atomic_replacement_retains_the_previous_generated_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "contract.json"
            path.write_text("old\n")
            with patch.object(capability.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    capability._write_contract_file(path, "new\n")
            self.assertEqual("old\n", path.read_text())
            self.assertEqual([path], list(path.parent.iterdir()))

    def test_stale_embedded_contract_is_rejected_without_rewriting_source_or_aar(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / capability.CONTRACT_JSON
            source.parent.mkdir(parents=True)
            expected = self.contract("b" * 64)
            source.write_text(json.dumps(expected))
            aar = root / "arupa-kernel.aar"
            with zipfile.ZipFile(aar, "w") as archive:
                archive.writestr(capability.CONTRACT_ASSET_NAME, json.dumps(self.contract("a" * 64)))
            before = (source.read_bytes(), aar.read_bytes())
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    capability.verify_aar_contract(aar, expected)
            self.assertEqual(before, (source.read_bytes(), aar.read_bytes()))


if __name__ == "__main__":
    unittest.main()
