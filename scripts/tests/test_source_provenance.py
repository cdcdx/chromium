import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import source_provenance


class DeliveryProvenanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'kernel').mkdir()
        (self.root / 'include').mkdir()
        (self.root / 'kernel/libarupa_kernel.so').write_bytes(b'newly compiled kernel')
        (self.root / 'include/arupa_kernel_capi.h').write_text(
            '#define ARUPA_KERNEL_ABI_MAJOR 1\n#define ARUPA_KERNEL_ABI_MINOR 61\n')
        self.stamp = {'schema': 2, 'source': {'abi': '1.61'},
                      'artifacts': {'libarupa_kernel.so': hashlib.sha256(b'newly compiled kernel').hexdigest()}}

    def seal(self):
        (self.root / 'source-provenance.json').write_text(json.dumps(self.stamp))
        sums = []
        for path in sorted(self.root.rglob('*')):
            if path.is_file() and path.name != 'SHA256SUMS.txt':
                sums.append(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.relative_to(self.root).as_posix())
        (self.root / 'SHA256SUMS.txt').write_text('\n'.join(sums) + '\n')

    def test_matching_delivery(self):
        self.seal()
        self.assertEqual(source_provenance.kernel_delivery_provenance(self.root)['source']['abi'], '1.61')

    def test_self_consistent_sums_do_not_authorize_an_old_artifact_stamp(self):
        self.stamp['artifacts']['libarupa_kernel.so'] = hashlib.sha256(b'previous kernel').hexdigest()
        self.seal()
        with self.assertRaisesRegex(RuntimeError, 'artifact provenance mismatch'):
            source_provenance.kernel_delivery_provenance(self.root)

    def test_old_abi_stamp_is_rejected(self):
        self.stamp['source']['abi'] = '1.60'
        self.seal()
        with self.assertRaisesRegex(RuntimeError, 'ABI differs'):
            source_provenance.kernel_delivery_provenance(self.root)

    def test_artifact_cannot_escape_kernel_directory(self):
        self.stamp['artifacts'] = {'../private': '0' * 64}
        self.seal()
        with self.assertRaisesRegex(RuntimeError, 'unsafe artifact'):
            source_provenance.kernel_delivery_provenance(self.root)


if __name__ == '__main__':
    unittest.main()
