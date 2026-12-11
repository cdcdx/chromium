import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(shutil.which('bash'), 'Bash is required for the build entry point')
class PandaStartTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='panda-start-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'start.sh', self.root / 'start.sh')
        scripts = self.root / 'scripts'
        scripts.mkdir()
        (scripts / 'package_panda_macos.py').write_text(
            'from pathlib import Path\n'
            'import os, sys\n'
            'root = Path(__file__).resolve().parents[1]\n'
            'assert (root / "out/.build.lock/pid").is_file()\n'
            '(root / "packager-called").touch()\n'
            'sys.exit(int(os.environ.get("PANDA_TEST_EXIT", "0")))\n', encoding='utf-8')
        self.env = {**os.environ, 'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']}

    def start(self, *args, exit_code=0):
        return subprocess.run(['bash', str(self.root / 'start.sh'), 'panda', *args],
                              env={**self.env, 'PANDA_TEST_EXIT': str(exit_code)}, capture_output=True, text=True)

    def test_default_starts_the_production_packager_and_cleans_lock(self):
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'packager-called').is_file())
        self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_explicit_production_propagates_the_packager_exit_code(self):
        result = self.start('release', 'prod', exit_code=17)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertTrue((self.root / 'packager-called').is_file())
        self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_unsupported_environment_or_configuration_stops_before_build(self):
        for args in [('release', 'test'), ('debug', 'prod')]:
            with self.subTest(args=args):
                result = self.start(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('panda release prod', result.stderr)
                self.assertFalse((self.root / 'packager-called').exists())
                self.assertFalse((self.root / 'out/.build.lock').exists())
