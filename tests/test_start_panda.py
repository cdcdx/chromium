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
        (self.root / 'one.sh').write_text('printf "%s\\n" "$*" >> "$(dirname "$0")/steps"\n', encoding='utf-8')
        tools = self.root / 'bin'
        tools.mkdir()
        uname = tools / 'uname'
        uname.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$TEST_BUILD_HOST"\n', encoding='utf-8')
        uname.chmod(0o755)
        (scripts / 'package_panda_macos.py').write_text(
            'from pathlib import Path\n'
            'import os, sys\n'
            'root = Path(__file__).resolve().parents[1]\n'
            'assert (root / "out/.build.lock/pid").is_file()\n'
            '(root / "packager-called").write_text(" ".join(sys.argv[1:]))\n'
            'sys.exit(int(os.environ.get("PANDA_TEST_EXIT", "0")))\n', encoding='utf-8')
        self.env = {**os.environ, 'PATH': os.pathsep.join((str(tools), str(Path(sys.executable).parent), os.environ['PATH']))}

    def start(self, *args, product='panda', host='Darwin', exit_code=0):
        return subprocess.run(['bash', str(self.root / 'start.sh'), product, *args],
                              env={**self.env, 'PANDA_TEST_EXIT': str(exit_code), 'TEST_BUILD_HOST': host},
                              capture_output=True, text=True)

    def test_flutter_forwards_variant_and_api_environment(self):
        (self.root / 'build.sh').write_text(
            'test -f "$(dirname "$0")/out/.build.lock/pid" || exit 42\n'
            'printf "%s\\n" "$*" > "$(dirname "$0")/steps"\n', encoding='utf-8')
        steps = self.root / 'steps'
        cases = [
            ((), 'release', 'prod'), (('release',), 'release', 'prod'), (('debug',), 'debug', 'prod'),
            (('DEBUG', 'TEST'), 'debug', 'test'), (('debug', 'prod'), 'debug', 'prod'),
            (('release', 'test'), 'release', 'test'), (('RELEASE', 'PrOd'), 'release', 'prod'),
        ]
        for host in ('Darwin', 'MINGW64_NT-10.0', 'Linux'):
            for args, variant, env in cases:
                with self.subTest(host=host, args=args):
                    steps.unlink(missing_ok=True)
                    result = self.start(*args, product='flutter', host=host)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(steps.read_text().splitlines(), [
                        f'nomad_flutter build package --variant {variant} --env {env} --sync-sdk',
                    ])
                    self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_flutter_rejects_invalid_arguments_before_building(self):
        for args in (('prod',), ('profile',), ('debug', 'preview'), ('release', 'prod', 'extra'),
                     ('debug', '--zip'), ('--dmg',)):
            with self.subTest(args=args):
                result = self.start(*args, product='flutter')
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertFalse((self.root / 'out').exists())

    def test_default_starts_the_production_packager_and_cleans_lock(self):
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'packager-called').is_file())
        self.assertEqual((self.root / 'packager-called').read_text(), '--env prod')
        self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_explicit_production_propagates_the_packager_exit_code(self):
        result = self.start('release', 'prod', exit_code=17)
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual((self.root / 'packager-called').read_text(), '--env prod')
        self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_macos_panda_requires_release_configuration(self):
        result = self.start('debug', 'prod')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('需要 release', result.stderr)
        self.assertFalse((self.root / 'packager-called').exists())
        self.assertFalse((self.root / 'out/.build.lock').exists())

    def test_nomad_on_macos_requests_dmg_from_the_same_build(self):
        result = self.start('--dmg', product='nomad')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'steps').read_text().splitlines(), [
            'build nomad_desktop build package --variant release --env prod --dmg',
        ])

    def test_nomad_on_macos_defaults_to_app(self):
        result = self.start(product='nomad')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'steps').read_text().splitlines(), [
            'build nomad_desktop build --variant release --env prod',
            'build nomad_desktop package --variant release --env prod',
        ])

    def test_panda_on_macos_uses_production_for_dmg_by_default(self):
        result = self.start('--dmg')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'packager-called').read_text(), '--env prod --dmg')

    def test_panda_on_macos_allows_an_explicit_test_package(self):
        result = self.start('release', '--dmg', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'packager-called').read_text(), '--env test --dmg')

    def test_nomad_on_linux_allows_an_explicit_test_package(self):
        result = self.start('release', 'test', product='nomad', host='Linux')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'steps').read_text().splitlines(), [
            'build nomad_desktop build --variant release --env test',
            'build nomad_desktop package --variant release --env test',
        ])

    def test_panda_defaults_to_production_delivery_directory(self):
        for host in ('Linux', 'MINGW64_NT-10.0'):
            with self.subTest(host=host):
                steps = self.root / 'steps'
                steps.unlink(missing_ok=True)
                result = self.start(host=host)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(steps.read_text().splitlines(), [
                    'build panda_desktop build --variant release --env prod',
                    'build panda_desktop package --variant release --env prod',
                ])

    def test_zip_only_changes_packaging_of_either_product(self):
        for host in ('Linux', 'MINGW64_NT-10.0'):
            for product in ('nomad', 'panda'):
                with self.subTest(host=host, product=product):
                    steps = self.root / 'steps'
                    steps.unlink(missing_ok=True)
                    result = self.start('--zip', product=product, host=host)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(steps.read_text().splitlines(), [
                        f'build {product}_desktop build --variant release --env prod',
                        f'build {product}_desktop package --variant release --env prod --zip',
                    ])

    def test_archive_flags_stop_on_the_wrong_platform(self):
        for host, flag in (('Linux', '--dmg'), ('Darwin', '--zip')):
            with self.subTest(host=host, flag=flag):
                result = self.start(flag, product='nomad', host=host)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse((self.root / 'steps').exists())

    def test_all_on_macos_defaults_to_production_and_allows_an_environment_override(self):
        cases = [((), 'prod'), (('release', 'test'), 'test'), (('release', 'prod'), 'prod')]
        for args, environment in cases:
            with self.subTest(args=args):
                steps = self.root / 'steps'
                steps.unlink(missing_ok=True)
                result = self.start(*args, '--dmg', product='all')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'build nomad_desktop build package --variant release --env {environment} --dmg',
                              steps.read_text().splitlines())
                self.assertEqual((self.root / 'packager-called').read_text(), f'--env {environment} --dmg')
