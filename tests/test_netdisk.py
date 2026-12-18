"""Delivery gates for the browser-owned Photon runtime (no external builds)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import build
import netdisk


class NetdiskTest(unittest.TestCase):
    def setUp(self):
        # Restoring empty environment variables via putenv deletes them on
        # Windows, which can break Git's inherited GIT_CONFIG_VALUE_* pairs.
        environment = patch.object(os, 'environ', os.environ.copy())
        environment.start()
        self.addCleanup(environment.stop)
        temporary = tempfile.TemporaryDirectory(prefix='Photon packaging ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.args = build.build_parser().parse_args(['nomad_desktop', '--no-web'])

    def write(self, relative, contents='fixture'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        return path

    def source(self):
        source = self.root / 'photon-desktop-nomad'
        self.write('photon-desktop-nomad/package.json', '{"version":"1.1.6"}')
        self.write('photon-desktop-nomad/src/main/embedded/runtime.ts')
        self.write('photon-desktop-nomad/.npmrc', 'private-token=not-a-runtime-file')
        self.write('photon-desktop-nomad/.env.production.local', 'VITE_AD_APP_KEY=excluded-fixture')
        for args in (['init', '-q'], ['add', '.'],
                     ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture']):
            subprocess.run(['git', '-C', str(source), *args], check=True, capture_output=True)
        return source

    def module(self, target='win', environment='sit', arch='x64'):
        module = self.root / ('module-' + target)
        platform = {'mac': 'darwin', 'linux': 'linux', 'win': 'win32'}[target]
        metadata = dict(id='photon', schemaVersion=1, authProtocol=1, enabled=True,
                        platform=platform, architecture=arch, environment=environment,
                        businessTokenMode='direct', accountApiOrigin='https://prod.invalid' if environment == 'production' else 'https://sit.invalid',
                        electron='Electron/electron', application='Photon/app.asar', workingDirectory='Photon',
                        adapter='PhotonAdapter/bootstrap.mjs', playerIcon='Player/icon', playerExecutable='Electron/electron',
                        runtimeLayout='shared-electron-v1')
        for key in ('electron', 'application', 'adapter', 'playerIcon', 'playerExecutable'):
            self.write(str(module.relative_to(self.root) / metadata[key]))
        self.write(str(module.relative_to(self.root) / 'PhotonAdapter/raw-frames.node'))
        (module / 'module.json').write_text(json.dumps(metadata))
        (module / 'runtime-components.json').write_text(json.dumps(dict(
            dependencyCheck=True, runtimeValidation='passed', nativeFrameValidation='passed')))
        self.write('nomad_desktop/Config/RemoteEnvironments.props',
                   '<Project><NomadTestDomain>https://sit.invalid</NomadTestDomain>'
                   '<NomadProductionDomain>https://prod.invalid</NomadProductionDomain></Project>')
        return module, metadata

    def validate(self, module, target='win', environment='sit', arch='x64'):
        return netdisk.validate_module(module, self.root / 'nomad_desktop', target, arch, environment)

    def test_default_includes_supported_targets_even_with_no_web(self):
        self.assertTrue(netdisk.enabled(self.args, 'win', 'x64'))
        self.assertTrue(netdisk.enabled(self.args, 'mac', 'arm64'))
        self.assertTrue(netdisk.enabled(self.args, 'mac', 'x64'))
        self.assertTrue(netdisk.enabled(self.args, 'linux', 'x64'))
        for target in [('linux', 'arm64'), ('win', 'arm64')]:
            self.assertFalse(netdisk.enabled(self.args, *target))
        self.args.no_netdisk = True
        self.assertFalse(netdisk.enabled(self.args, 'win', 'x64'))
        self.assertEqual(netdisk.source_identity(self.root, self.args, 'win', 'x64')['reason'], 'disabled')
        self.assertEqual(netdisk.source_identity(self.root, self.args, 'mac', 'x64')['reason'], 'disabled')

    def test_browser_sources_are_separate_and_panda_is_production_only(self):
        self.assertEqual(netdisk.source_directory(self.root, self.args), self.root / 'photon-desktop-nomad')
        self.assertEqual(netdisk.source_directory(self.root, self.args, 'panda_desktop'),
                         self.root / 'photon-desktop-panda')
        with self.assertRaisesRegex(RuntimeError, '只提供生产内嵌'):
            netdisk.source_identity(self.root, self.args, 'linux', 'x64', 'panda_desktop')
        self.args.photon_source = self.root / 'custom-checkout'
        self.assertEqual(netdisk.source_directory(self.root, self.args, 'panda_desktop'),
                         self.args.photon_source)

    def test_source_pin_detects_edits_and_environment_but_excludes_credentials(self):
        self.source()
        initial = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        self.assertEqual(initial['environment'], 'sit')
        self.write('photon-desktop-nomad/.npmrc', 'private-token=replaced')
        self.write('photon-desktop-nomad/.env.production.local', 'VITE_AD_APP_KEY=changed-fixture')
        self.assertEqual(initial, netdisk.source_identity(self.root, self.args, 'win', 'x64'))
        self.assertNotIn('.env.production.local', netdisk.source_files(self.root / 'photon-desktop-nomad'))
        self.write('photon-desktop-nomad/src/main/embedded/runtime.ts', 'changed source')
        edited = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        self.assertNotEqual(initial['sourceSha256'], edited['sourceSha256'])
        self.assertEqual(initial['commit'], edited['commit'])
        self.args.env = 'prod'
        self.assertEqual(netdisk.source_identity(self.root, self.args, 'mac', 'arm64')['environment'], 'production')

    def test_child_environment_removes_stale_build_overrides(self):
        source = self.source()
        identity = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        with patch.dict(os.environ, {'VITE_API_BASE_URL': 'https://wrong.invalid',
                        'MAIN_VITE_CUSTOMER_SECRET': 'local-only',
                        'PHOTON_INSTALLER_CONFIG': 'standalone.json', 'NOMAD_PHOTON_ELECTRON_DIST': 'wrong',
                        'ELECTRON_RUN_AS_NODE': '1'}):
            env = netdisk.child_environment(source, self.root / 'scratch', identity)
        for key in ['VITE_API_BASE_URL', 'MAIN_VITE_CUSTOMER_SECRET', 'PHOTON_INSTALLER_CONFIG',
                    'NOMAD_PHOTON_ELECTRON_DIST', 'ELECTRON_RUN_AS_NODE']:
            self.assertNotIn(key, env)
        self.assertEqual(env['NPM_CONFIG_USERCONFIG'], str(source / '.npmrc'))
        self.assertIn('-embedded-sit-', env['VITE_SENTRY_RELEASE'])

    def test_nomad_keeps_user_login_outside_snapshot(self):
        source = self.source()
        identity = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        user = self.write('user/.npmrc', 'fixture-login')
        scratch = self.root / 'scratch'
        with patch.dict(os.environ, {'NPM_CONFIG_USERCONFIG': str(user)}):
            env = netdisk.child_environment(source, scratch, identity)
        self.assertEqual(env['NPM_CONFIG_USERCONFIG'], str(source / '.npmrc'))
        self.assertEqual(env['NPM_CONFIG_GLOBALCONFIG'], str(user))
        self.assertFalse((scratch / '.npmrc').exists())

    def test_store_permission_failure_retries_only_in_snapshot(self):
        snapshot = self.root / 'scratch/photon-source'
        self.write('scratch/photon-source/node_modules/partial')
        self.write('photon-desktop-nomad/node_modules/keep')
        store = self.root / '.tools/photon-pnpm-store'
        error = rb"ERR_PNPM_EPERM open 'D:\.pnpm-store\v3\files\bf" + b'\\' + b'0' * 126
        failed = subprocess.CompletedProcess([], 1, stdout=error)
        ok = subprocess.CompletedProcess([], 0, stdout=b'')
        with patch.object(netdisk.subprocess, 'run', side_effect=[failed, ok]) as run:
            netdisk.run(['install'], snapshot, {}, 'install', private=True, fallback_store=store)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].kwargs['env'], {})
        self.assertEqual(run.call_args.kwargs['env']['NPM_CONFIG_STORE_DIR'], str(store))
        self.assertEqual(run.call_args.kwargs['env']['NPM_CONFIG_PACKAGE_IMPORT_METHOD'], 'copy')
        self.assertFalse((snapshot / 'node_modules').exists())
        self.assertTrue((self.root / 'photon-desktop-nomad/node_modules/keep').is_file())

    def test_private_errors_distinguish_auth_and_deny_raw_output(self):
        for code in ('ERR_PNPM_FETCH_401', 'ERR_PNPM_FETCH_403', 'ERR_PNPM_EACCES', 'ERR_PNPM_UNKNOWN_SECRET'):
            error = (code + ' https://private.invalid/ Authorization: Bearer hidden-value').encode()
            failed = subprocess.CompletedProcess([], 1, stdout=error)
            with self.subTest(code=code), patch.object(netdisk.subprocess, 'run', return_value=failed) as run:
                with self.assertRaises(RuntimeError) as raised:
                    netdisk.run(['install'], self.root, {}, 'install', private=True, fallback_store=self.root / 'store')
                run.assert_called_once()
                message = str(raised.exception)
                self.assertIn(code if code in netdisk.PNPM_FAILURES else '退出码 1', message)
                self.assertNotRegex(message, 'private.invalid|Authorization|hidden-value|SECRET')

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required to parse Photon dotenv')
    def test_production_monitoring_gets_only_selected_credentials(self):
        node = shutil.which('node')
        source = self.source()
        self.write('photon-desktop-nomad/.env.production.local',
                   'VITE_AD_APP_KEY="file # advertisement"\nMAIN_VITE_CUSTOMER_SECRET=file-customer\n'
                   'VITE_API_BASE_URL=https://wrong.invalid\nUNRELATED=ignored\n')
        inherited = {'VITE_AD_APP_KEY': ' shell-advertisement ', 'VITE_API_BASE_URL': 'https://wrong.invalid',
                     'MAIN_VITE_CUSTOMER_SECRET': ''}
        with patch.dict(os.environ, inherited):
            env = netdisk.child_environment(source, self.root / 'scratch',
                netdisk.source_identity(self.root, self.args, 'win', 'x64'))
            self.assertEqual(netdisk.monitoring_environment(node, source, 'sit', env), env)
            built = netdisk.monitoring_environment(node, source, 'production', env)
        self.assertEqual(built, {**env, 'VITE_AD_APP_KEY': 'shell-advertisement',
                                'MAIN_VITE_CUSTOMER_SECRET': 'file-customer'})
        with patch.dict(os.environ, {'VITE_AD_APP_KEY': ' ', 'MAIN_VITE_CUSTOMER_SECRET': 'shell-customer'}):
            built = netdisk.monitoring_environment(node, source, 'production', env)
        self.assertEqual(built, {**env, 'VITE_AD_APP_KEY': 'file # advertisement',
                                'MAIN_VITE_CUSTOMER_SECRET': 'shell-customer'})

    def test_dependency_cache_requires_current_pnpm_lock(self):
        source = self.source()
        self.write('photon-desktop-nomad/pnpm-lock.yaml', 'current: lock\n')
        self.assertFalse(netdisk.installed_dependencies_match_lockfile(source))
        self.write('photon-desktop-nomad/node_modules/.pnpm/lock.yaml', 'old: lock\n')
        self.assertFalse(netdisk.installed_dependencies_match_lockfile(source))
        self.write('photon-desktop-nomad/node_modules/.pnpm/lock.yaml').write_bytes(b'current: lock\r\n')
        self.assertTrue(netdisk.installed_dependencies_match_lockfile(source))

    def test_windows_native_build_uses_the_inherited_node_gyp(self):
        gyp = self.write('recent node-gyp/bin/node-gyp.js')
        env = {'NPM_CONFIG_NODE_GYP': str(gyp)}
        with patch.object(netdisk.subprocess, 'check_output', return_value='{"version":"22.22.0","gyp":"unused"}'), \
             patch.object(netdisk, 'run') as run:
            netdisk.prepare_native_tools('node', 'win', self.root, self.root, env)
        self.assertEqual(env['npm_config_node_gyp'], str(gyp))
        self.assertNotIn('NPM_CONFIG_NODE_GYP', env)
        self.assertEqual(run.call_args.args[0][1], str(gyp))

    def test_embedded_profile_uses_selected_browser_account_origin(self):
        self.module()
        for environment, origin in [('production', 'https://prod.invalid'), ('sit', 'https://sit.invalid')]:
            with self.subTest(environment=environment):
                profile = self.write(f'scratch/.env.{environment}',
                    'export VITE_NOMAD_AUTH_BASE_URL = https://standalone.invalid\nVITE_NOMAD_NETDISK_TOKEN_MODE=direct\n')
                netdisk.pin_embedded_account_profile(profile.parent, self.root / 'nomad_desktop', environment)
                self.assertEqual(profile.read_text(encoding='utf-8'),
                                 f'VITE_NOMAD_NETDISK_TOKEN_MODE=direct\nVITE_NOMAD_AUTH_BASE_URL={origin}\n')

    def test_validates_both_layouts_and_both_environments(self):
        for target, arch in [('mac', 'arm64'), ('mac', 'x64'), ('win', 'x64'), ('linux', 'x64')]:
            for environment in ['sit', 'production']:
                with self.subTest(target=target, environment=environment):
                    module, _ = self.module(target, environment, arch)
                    self.assertEqual(self.validate(module, target, environment, arch)['environment'], environment)

    def test_mac_intel_rejects_wrong_architecture_and_unvalidated_frame_adapter(self):
        module, _ = self.module('mac')
        with self.assertRaisesRegex(RuntimeError, '架构'):
            self.validate(module, 'mac', arch='arm64')
        (module / 'runtime-components.json').write_text(
            '{"dependencyCheck":true,"runtimeValidation":"passed","nativeFrameValidation":"not_executed"}')
        with self.assertRaisesRegex(RuntimeError, 'Electron 运行验证'):
            self.validate(module, 'mac')

    def test_rejects_wrong_account_origin_and_protocol(self):
        module, metadata = self.module()
        for key, value in [('accountApiOrigin', 'https://wrong.invalid'), ('authProtocol', 2),
                           ('businessTokenMode', 'exchange'), ('environment', 'production'), ('architecture', 'arm64')]:
            with self.subTest(key=key):
                (module / 'module.json').write_text(json.dumps({**metadata, key: value}))
                with self.assertRaises(RuntimeError):
                    self.validate(module)

    def test_rejects_missing_runtime_and_path_escape(self):
        module, metadata = self.module()
        for relative in ['../outside', '/absolute', 'D:/outside', 'Photon/missing.asar']:
            (module / 'module.json').write_text(json.dumps({**metadata, 'application': relative}))
            with self.subTest(relative=relative), self.assertRaises(RuntimeError):
                self.validate(module)
        (module / 'module.json').write_text(json.dumps(metadata))
        (module / 'PhotonAdapter/raw-frames.node').unlink()
        with self.assertRaisesRegex(RuntimeError, '原生帧'):
            self.validate(module)

    def test_rejects_unexecuted_native_validation_and_private_config(self):
        module, _ = self.module()
        report = module / 'runtime-components.json'
        report.write_text('{"dependencyCheck":true,"runtimeValidation":"not_executed"}')
        with self.assertRaisesRegex(RuntimeError, '目标平台'):
            self.validate(module)
        report.write_text('{"dependencyCheck":true,"runtimeValidation":"passed"}')
        for name in ['.npmrc', '.env.production.local']:
            with self.subTest(name=name):
                configuration = module / name
                configuration.write_text('private configuration')
                with self.assertRaisesRegex(RuntimeError, '凭据'):
                    self.validate(module)
                configuration.unlink()

    def test_package_rejects_missing_module_and_stale_pin(self):
        self.source()
        output = self.root / 'delivery'
        output.mkdir()
        with self.assertRaises(FileNotFoundError):
            netdisk.validate_payload(self.root, self.args, 'win', 'x64', output)
        module, _ = self.module()
        (output / 'Modules').mkdir()
        module.rename(output / 'Modules/Netdisk')
        pin = output / 'Modules/Netdisk/source-pin.json'
        pin.write_text(json.dumps(netdisk.source_identity(self.root, self.args, 'win', 'x64')))
        netdisk.validate_payload(self.root, self.args, 'win', 'x64', output)
        self.write('photon-desktop-nomad/src/main/embedded/runtime.ts', 'edited after build')
        with self.assertRaisesRegex(RuntimeError, '源码不一致'):
            netdisk.validate_payload(self.root, self.args, 'win', 'x64', output)
