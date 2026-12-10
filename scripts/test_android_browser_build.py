"""Android host selection and delivery isolation; Gradle is replaced with APK fixtures."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build
import nomad
import fetch as F

VERSION = '154.0.8037.21'


def host_fixture(root, project, arch='arm64'):
    repo = root / project
    repo.mkdir(exist_ok=True)
    (repo / 'gradlew').write_text('# fixture: never executed\n')
    aar = repo / f'app/libs/kernel/{arch}/arupa-kernel.aar'
    aar.parent.mkdir(parents=True, exist_ok=True)
    abi = {'arm64': 'arm64-v8a', 'x64': 'x86_64'}[arch]
    with zipfile.ZipFile(aar, 'w') as archive:
        archive.writestr(f'jni/{abi}/libarupakernel.so', b'fixture-kernel')
    manifest = repo / 'tools/ci/runtime-manifest.json'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    files = json.loads(manifest.read_text())['files'] if manifest.exists() else {}
    files[aar.relative_to(repo).as_posix()] = nomad.digest(aar)
    manifest.write_text(json.dumps({'files': files}))
    return repo


class AndroidBrowserBuildTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.addCleanup(patch.stopall)
        patch.object(F, 'DRY_RUN', False).start()
        patch.object(F, 'log').start()
        patch.object(F, 'action').start()

    def args(self, project, *extra):
        return build.build_parser().parse_args([
            project, 'build', 'package', '--os', 'android', '--arch', 'arm64',
            '--ver', VERSION, '--variant', 'debug', '--jobs', '1', '--keep', '1',
            '--dist-dir', str(self.root / 'dist'), *extra])

    def test_cli_defaults_both_hosts_to_android_arm64_build_and_package(self):
        for project in ('nomad_android', 'panda_android'):
            with self.subTest(project=project), patch.object(nomad, 'run') as run:
                self.assertEqual(0, build.main([project, '--ver', VERSION, '--dry-run']))
                call = run.call_args.args
                self.assertEqual((project, 'android', ('arm64',), VERSION, {'build', 'package'}), call[2:])

    def test_cli_all_architectures_reaches_panda_browser_backend(self):
        with patch.object(nomad, 'run') as run:
            build.main(['panda_android', 'build', 'package', '--os', 'android',
                        '--arch', 'all', '--ver', VERSION, '--dry-run'])
            self.assertEqual(('x64', 'arm64'), run.call_args.args[4])

    def test_cli_rejects_desktop_os_and_publish_for_panda(self):
        for extra in (['--os', 'linux'], ['publish', '--os', 'android']):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as failure:
                build.main(['panda_android', *extra, '--dry-run', '--ver', VERSION])
            self.assertEqual(2, failure.exception.code)

    def test_panda_rejects_kernel_gn_and_pc_delivery_options(self):
        for option, value in (('--args', 'build/android/args.gn'), ('--delivery', 'kernel-sdk')):
            args = self.args('panda_android', option, value)
            with self.subTest(option=option), self.assertRaises(RuntimeError):
                nomad.run(self.root, args, 'panda_android', 'android', ('arm64',), VERSION, {'build'})

    def test_two_hosts_and_two_architectures_build_and_package_independently(self):
        calls = []
        def gradle(command, cwd):
            command = list(map(str, command))
            calls.append((command, cwd))
            self.assertEqual(str(cwd / 'gradlew'), command[1])
            self.assertIn(':app:assembleDebug', command)
            arch = next(value.split('=', 1)[1] for value in command if value.startswith('-PkernelAbi='))
            abi = {'arm64': 'arm64-v8a', 'x64': 'x86_64'}[arch]
            folder = cwd / 'app/build/outputs/apk/debug'
            folder.mkdir(parents=True, exist_ok=True)
            # Intentionally use identical APK filenames for both products and ABIs.
            with zipfile.ZipFile(folder / 'browser.apk', 'w') as archive:
                archive.writestr(f'lib/{abi}/libarupakernel.so', b'fixture-library')
                archive.writestr('assets/project.txt', cwd.name)
        with patch.object(nomad, 'prepare_android_sdk') as sdk, patch.object(F, 'run', side_effect=gradle):
            for project in ('nomad_android', 'panda_android'):
                for arch in ('x64', 'arm64'):
                    host_fixture(self.root, project, arch)
                args = self.args(project, '--zip')
                nomad.run(self.root, args, project, 'android', ('x64', 'arm64'), VERSION, {'build', 'package'})
            self.assertEqual(4, sdk.call_count)
        self.assertEqual(['nomad_android', 'nomad_android', 'panda_android', 'panda_android'],
                         [cwd.name for _, cwd in calls])
        for product in ('nomad', 'panda'):
            for arch in ('x64', 'arm64'):
                name = f'{product}-android-{arch}-{VERSION}-debug'
                output = self.root / 'out' / name
                delivered = self.root / 'dist' / (name + '-1')
                manifest = json.loads((delivered / 'build-manifest.json').read_text())
                self.assertEqual(product + '_android', manifest['identity']['project'])
                self.assertEqual(nomad.digest(output / 'browser.apk'), manifest['files']['browser.apk'])
                self.assertEqual((output / 'browser.apk').read_bytes(), (delivered / 'browser.apk').read_bytes())
                with zipfile.ZipFile(delivered / 'browser.apk') as apk:
                    self.assertEqual(product + '_android', apk.read('assets/project.txt').decode())
                self.assertTrue(Path(str(delivered) + '.zip').is_file())
        # A subsequent Panda package prunes only Panda's previous delivery.
        args = self.args('panda_android')
        nomad.run(self.root, args, 'panda_android', 'android', ('arm64',), VERSION, {'package'})
        self.assertTrue((self.root / 'dist' / f'nomad-android-arm64-{VERSION}-debug-1').is_dir())
        self.assertFalse((self.root / 'dist' / f'panda-android-arm64-{VERSION}-debug-1').exists())
        self.assertTrue((self.root / 'dist' / f'panda-android-arm64-{VERSION}-debug-2').is_dir())

    def test_same_android_project_cannot_build_or_package_concurrently(self):
        args = self.args('panda_android')
        with nomad.android_workspace_lock(self.root, 'panda_android'), \
                patch.object(F, 'run') as command:
            for actions in ({'build'}, {'package'}):
                with self.subTest(actions=actions), self.assertRaisesRegex(RuntimeError, '已有构建或打包任务'):
                    nomad.run(self.root, args, 'panda_android', 'android', ('arm64',), VERSION, actions)
            command.assert_not_called()

    def test_nomad_and_panda_use_separate_locks(self):
        with nomad.android_workspace_lock(self.root, 'nomad_android'):
            with nomad.android_workspace_lock(self.root, 'panda_android'):
                pass

    def test_android_lock_is_released_on_failure(self):
        with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
            with nomad.android_workspace_lock(self.root, 'panda_android'):
                raise RuntimeError('fixture failure')
        with nomad.android_workspace_lock(self.root, 'panda_android'):
            pass

    def test_missing_release_signing_stops_before_clean_or_version_allocation(self):
        repo = host_fixture(self.root, 'panda_android')
        version = repo / 'app/build.gradle'
        version.write_text('def appVersionCode = 101\ndef appVersionName = "1.0.1"\n')
        before = version.read_bytes()
        args = self.args('panda_android', '--variant', 'release')
        with patch.object(nomad, 'prepare_android_sdk'), patch.object(F, 'run') as command, \
                self.assertRaisesRegex(RuntimeError, 'Release 签名配置缺失'):
            nomad.android_build(self.root, args, 'panda_android', 'arm64', self.root / 'out/panda')
        command.assert_not_called()
        self.assertEqual(before, version.read_bytes())

    def test_release_signing_validation_runs_before_assemble(self):
        repo = host_fixture(self.root, 'panda_android')
        (repo / 'keystore.properties').write_text('# signing configuration fixture\n')
        args = self.args('panda_android', '--variant', 'release')
        with patch.object(nomad, 'prepare_android_sdk'), patch.object(F, 'run') as command:
            # The fake Gradle produces no APK, after recording both task calls.
            with self.assertRaisesRegex(RuntimeError, 'Gradle 未产出 APK'):
                nomad.android_build(self.root, args, 'panda_android', 'arm64', self.root / 'out/panda')
        self.assertEqual(':app:validateSigningRelease', command.call_args_list[0].args[0][2])
        self.assertEqual('clean', command.call_args_list[1].args[0][2])
        self.assertEqual(':app:assembleRelease', command.call_args_list[1].args[0][3])

    def test_invalid_release_signing_does_not_reach_clean(self):
        repo = host_fixture(self.root, 'panda_android')
        (repo / 'keystore.properties').write_text('# invalid signing fixture\n')
        args = self.args('panda_android', '--variant', 'release')
        with patch.object(nomad, 'prepare_android_sdk'), \
                patch.object(F, 'run', side_effect=RuntimeError('signing validation failed')) as command, \
                self.assertRaisesRegex(RuntimeError, 'signing validation failed'):
            nomad.android_build(self.root, args, 'panda_android', 'arm64', self.root / 'out/panda')
        self.assertEqual(1, command.call_count)
        self.assertEqual(':app:validateSigningRelease', command.call_args.args[0][2])

    def test_missing_panda_does_not_fall_back_to_nomad(self):
        host_fixture(self.root, 'nomad_android')
        with patch.object(F, 'run') as command, self.assertRaisesRegex(RuntimeError, 'panda_android/gradlew'):
            nomad.android_build(self.root, self.args('panda_android'), 'panda_android',
                                'arm64', self.root / 'out/panda')
        command.assert_not_called()

    def test_panda_aar_abi_and_manifest_checks_still_fail_closed(self):
        repo = host_fixture(self.root, 'panda_android')
        aar = repo / 'app/libs/kernel/arm64/arupa-kernel.aar'
        for wrong_abi in (True, False):
            with zipfile.ZipFile(aar, 'w') as archive:
                archive.writestr('jni/x86_64/libarupakernel.so' if wrong_abi else
                                 'jni/arm64-v8a/libarupakernel.so', b'tampered')
            expected = 'AAR 缺少' if wrong_abi else '指纹不匹配'
            with self.subTest(wrong_abi=wrong_abi), patch.object(nomad, 'prepare_android_sdk'), \
                    patch.object(F, 'run') as command, self.assertRaisesRegex(RuntimeError, expected):
                nomad.android_build(self.root, self.args('panda_android'), 'panda_android',
                                    'arm64', self.root / 'out/panda')
            command.assert_not_called()

    def test_mismatch_reports_delivery_and_verified_matching_local_sdk(self):
        repo = host_fixture(self.root, 'panda_android')
        manifest = repo / 'tools/ci/runtime-manifest.json'
        record = json.loads(manifest.read_text())
        record['kernelDeliveryId'] = VERSION + '+98'
        manifest.write_text(json.dumps(record))
        aar = repo / 'app/libs/kernel/arm64/arupa-kernel.aar'
        with zipfile.ZipFile(aar, 'a') as archive:
            archive.writestr('classes.jar', b'new-java')
        stage = self.root / 'dist' / f'arupa-android-{VERSION}-static-99'
        sdk_aar = stage / 'kernel/arm64/arupa-kernel.aar'
        sdk_aar.parent.mkdir(parents=True)
        sdk_aar.write_bytes(aar.read_bytes())
        (stage / 'capability-manifest.json').write_text(json.dumps({
            'locked_sha256': {'arm64/arupa-kernel.aar': nomad.digest(aar)}}))
        with patch.object(nomad, 'prepare_android_sdk'), patch.object(F, 'run') as command, \
                self.assertRaises(RuntimeError) as failure:
            nomad.android_build(self.root, self.args('panda_android'), 'panda_android',
                                'arm64', self.root / 'out/panda')
        message = str(failure.exception)
        self.assertIn(VERSION + '+98', message)
        self.assertIn(nomad.digest(aar), message)
        self.assertIn(str(stage), message)
        self.assertIn('install-arupa-android-delivery.py', message)
        command.assert_not_called()

    def test_mismatch_does_not_recommend_a_corrupt_local_sdk(self):
        repo = host_fixture(self.root, 'panda_android')
        aar = repo / 'app/libs/kernel/arm64/arupa-kernel.aar'
        actual = nomad.digest(aar)
        stage = self.root / 'dist' / f'arupa-android-{VERSION}-static-99'
        candidate = stage / 'kernel/arm64/arupa-kernel.aar'
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b'corrupt')
        (stage / 'capability-manifest.json').write_text(json.dumps({
            'locked_sha256': {'arm64/arupa-kernel.aar': actual}}))
        message = nomad.android_delivery_mismatch(self.root, self.args('panda_android'), repo,
            'arm64', aar, repo / 'tools/ci/runtime-manifest.json', 'old', actual)
        self.assertNotIn('匹配当前 AAR 的本地交付', message)
        self.assertIn('<完整SDK目录>', message)


if __name__ == '__main__':
    unittest.main()
