"""Delivery gates for the browser-owned Photon runtime (no external builds)."""
import json
import os
from pathlib import Path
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
        temporary = tempfile.TemporaryDirectory(prefix='Photon packaging ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.args = build.build_parser().parse_args(['nomad_desktop', '--no-web'])

    def write(self, relative, contents='fixture'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')
        return path

    def source(self):
        source = self.root / 'photon-desktop'
        self.write('photon-desktop/package.json', '{"version":"1.1.6"}')
        self.write('photon-desktop/src/main/embedded/runtime.ts')
        self.write('photon-desktop/.npmrc', 'private-token=not-a-runtime-file')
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

    def test_source_pin_detects_edits_and_environment_but_excludes_credentials(self):
        self.source()
        initial = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        self.assertEqual(initial['environment'], 'sit')
        self.write('photon-desktop/.npmrc', 'private-token=replaced')
        self.assertEqual(initial, netdisk.source_identity(self.root, self.args, 'win', 'x64'))
        self.write('photon-desktop/src/main/embedded/runtime.ts', 'changed source')
        edited = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        self.assertNotEqual(initial['sourceSha256'], edited['sourceSha256'])
        self.assertEqual(initial['commit'], edited['commit'])
        self.args.env = 'prod'
        self.assertEqual(netdisk.source_identity(self.root, self.args, 'mac', 'arm64')['environment'], 'production')

    def test_child_environment_removes_stale_build_overrides(self):
        source = self.source()
        identity = netdisk.source_identity(self.root, self.args, 'win', 'x64')
        with patch.dict(os.environ, {'VITE_API_BASE_URL': 'https://wrong.invalid',
                        'PHOTON_INSTALLER_CONFIG': 'standalone.json', 'NOMAD_PHOTON_ELECTRON_DIST': 'wrong',
                        'ELECTRON_RUN_AS_NODE': '1'}):
            env = netdisk.child_environment(source, self.root / 'scratch', identity)
        for key in ['VITE_API_BASE_URL', 'PHOTON_INSTALLER_CONFIG', 'NOMAD_PHOTON_ELECTRON_DIST', 'ELECTRON_RUN_AS_NODE']:
            self.assertNotIn(key, env)
        self.assertEqual(env['NPM_CONFIG_USERCONFIG'], str(source / '.npmrc'))
        self.assertIn('-embedded-sit-', env['VITE_SENTRY_RELEASE'])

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
        (module / '.npmrc').write_text('private configuration')
        with self.assertRaisesRegex(RuntimeError, '凭据'):
            self.validate(module)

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
        self.write('photon-desktop/src/main/embedded/runtime.ts', 'edited after build')
        with self.assertRaisesRegex(RuntimeError, '源码不一致'):
            netdisk.validate_payload(self.root, self.args, 'win', 'x64', output)
