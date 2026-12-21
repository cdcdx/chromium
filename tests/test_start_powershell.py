import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which('powershell') or shutil.which('pwsh')


@unittest.skipUnless(POWERSHELL, 'PowerShell is required')
class PowerShellStartTest(unittest.TestCase):
    def run_start(self, *arguments, fail_build=False, lock_owner=None):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / 'start.ps1'
            shutil.copy2(ROOT / 'start.ps1', script)
            log = root / 'calls.log'
            lock = root / 'out/.build.lock'
            if lock_owner is not None:
                lock.mkdir(parents=True)
                (lock / 'pid').write_text(str(lock_owner))
            (root / 'one.ps1').write_text("""\
if ($args[2] -ne 'publish' -and (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'out/.build.lock/pid')) -ne "$PID") { exit 24 }
[IO.File]::AppendAllText((Join-Path $PSScriptRoot 'calls.log'), (($args -join ' ') + [Environment]::NewLine))
if ($env:TEST_START_FAIL_BUILD -eq '1' -and $args[2] -eq 'build') { exit 23 }
exit 0
""", encoding='ascii')
            env = {**os.environ, 'TEST_START_FAIL_BUILD': '1' if fail_build else '0'}
            result = subprocess.run(
                [POWERSHELL, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(script), *arguments],
                cwd=root, env=env, capture_output=True, timeout=20)
            calls = log.read_text(encoding='utf-8').splitlines() if log.is_file() else []
            if lock_owner == os.getpid():
                self.assertEqual((lock / 'pid').read_text(), str(lock_owner))
            else:
                self.assertFalse(lock.exists())
            return result, calls

    def test_flutter_builds_and_packages_the_requested_variant_and_environment(self):
        cases = [
            ((), 'release', 'prod'), (('release',), 'release', 'prod'), (('DeBuG',), 'debug', 'prod'),
            (('debug', 'test'), 'debug', 'test'), (('debug', 'prod'), 'debug', 'prod'),
            (('release', 'test'), 'release', 'test'), (('release', 'PrOd'), 'release', 'prod'),
        ]
        for options, variant, environment in cases:
            with self.subTest(options=options):
                result, calls = self.run_start('FlUtTeR', *options)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual([f'build nomad_flutter build package --variant {variant} --env {environment} --sync-sdk'], calls)

    def test_flutter_rejects_unknown_variants_environments_extra_arguments_and_packaging(self):
        for options in (('prod',), ('profile',), ('debug', 'preview'), ('release', 'prod', 'extra'), ('--zip',), ('--dmg',)):
            with self.subTest(options=options):
                result, calls = self.run_start('flutter', *options)
                self.assertEqual(1, result.returncode)
                self.assertEqual([], calls)

    def test_flutter_respects_live_lock_and_reclaims_stale_lock_on_failure(self):
        result, calls = self.run_start('flutter', lock_owner=os.getpid())
        self.assertEqual(1, result.returncode)
        self.assertIn(str(os.getpid()).encode(), result.stderr)
        self.assertEqual([], calls)
        result, calls = self.run_start('flutter', lock_owner=2147483647, fail_build=True)
        self.assertEqual(23, result.returncode, result.stderr)
        self.assertEqual(['build nomad_flutter build package --variant release --env prod --sync-sdk'], calls)

    def test_browsers_default_to_production_directory(self):
        for product in ('nomad', 'panda'):
            with self.subTest(product=product):
                result, calls = self.run_start(product)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual([
                    f'build {product}_desktop build --variant release --env prod',
                    f'build {product}_desktop package --variant release --env prod',
                ], calls)

    def test_zip_is_forwarded_only_to_package(self):
        for product, variant in (('nomad', 'release'), ('panda', 'debug')):
            with self.subTest(product=product, variant=variant):
                result, calls = self.run_start(product, variant, '--zip', 'test')
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual([
                    f'build {product}_desktop build --variant {variant} --env test',
                    f'build {product}_desktop package --variant {variant} --env test --zip',
                ], calls)

    def test_all_preserves_the_kernel_zip_and_can_request_both_browser_zips(self):
        result, calls = self.run_start('all', 'debug', '--zip')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([
            'build arupa_desktop gen build --jobs 8',
            'build arupa_desktop package --zip',
            'build nomad_desktop build --variant debug --env prod',
            'build nomad_desktop package --variant debug --env prod --zip',
            'build panda_desktop build --variant release --env prod',
            'build panda_desktop package --variant release --env prod --zip',
        ], calls)

    def test_all_applies_an_explicit_environment_to_both_browsers(self):
        for environment in ('test', 'prod'):
            with self.subTest(environment=environment):
                result, calls = self.run_start('all', 'release', environment)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual([
                    'build arupa_desktop gen build --jobs 8',
                    'build arupa_desktop package --zip',
                    f'build nomad_desktop build --variant release --env {environment}',
                    f'build nomad_desktop package --variant release --env {environment}',
                    f'build panda_desktop build --variant release --env {environment}',
                    f'build panda_desktop package --variant release --env {environment}',
                ], calls)

    def test_dmg_is_rejected_before_invoking_build(self):
        for product in ('nomad', 'panda'):
            with self.subTest(product=product):
                result, calls = self.run_start(product, '--dmg')
                self.assertEqual(1, result.returncode)
                self.assertIn(b'--dmg', result.stderr)
                self.assertEqual([], calls)

    def test_build_failure_stops_before_zip_packaging(self):
        result, calls = self.run_start('nomad', '--zip', fail_build=True)
        self.assertEqual(23, result.returncode)
        self.assertEqual(['build nomad_desktop build --variant release --env prod'], calls)
