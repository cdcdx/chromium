import argparse
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import build
import panda
from package_panda_macos import package_delivery


class PandaDeliveryTest(unittest.TestCase):
    def test_windows_and_linux_default_to_production_with_embedded_netdisk(self):
        configurations = [((), 'prod', False), (('--env', 'test'), 'test', True)]
        for target in ('win', 'linux'):
            for options, environment, no_netdisk in configurations:
                with self.subTest(target=target, environment=environment):
                    with patch.object(build.F, 'DRY_RUN', False), patch.object(panda, 'run') as run:
                        self.assertEqual(build.main([
                            'panda_desktop', '--os', target, '--arch', 'x64',
                            '--ver', '154.0.8037.21', '--dry-run', *options,
                        ]), 0)

                    _, args, project, target_platform, _, _, actions = run.call_args.args
                    self.assertEqual((project, target_platform, args.env, args.no_netdisk),
                                     ('panda_desktop', target, environment, no_netdisk))
                    self.assertEqual(actions, {'build', 'package'})

    def test_macos_deliveries_put_both_formats_in_a_numbered_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dist = root / 'dist'
            prefix = 'panda-mac-arm64-154.0.8037.21-release-prod'
            (dist / (prefix + '-4')).mkdir(parents=True)
            legacy = dist / 'panda-mac-arm64-release-prod' / '20261211-165750' / 'panda'
            legacy.mkdir(parents=True)

            def package_native(command, _cwd):
                output = Path(command[-1]) / 'panda'
                output.mkdir()
                self.assertEqual('--netdisk-module' in command, 'Production' in command)
                if '--app' in command:
                    (output / '熊猫浏览器.app').mkdir()
                else:
                    (output / 'panda.dmg').write_bytes(b'packed')

            with patch('package_panda_macos.F.run', side_effect=package_native):
                app = package_delivery(['package.py', 'Production', '--app'], root, root / 'Netdisk',
                                       dist, 'arm64', '154.0.8037.21', environment='prod')
                dmg = package_delivery(['package.py', 'Production'], root, root / 'Netdisk',
                                       dist, 'arm64', '154.0.8037.21', environment='prod')
                test_app = package_delivery(['package.py', 'Test', '--app'], root, None,
                                            dist, 'arm64', '154.0.8037.21', environment='test')
                test_dmg = package_delivery(['package.py', 'Test'], root, None,
                                            dist, 'arm64', '154.0.8037.21', environment='test')

            self.assertEqual(app, dist / (prefix + '-5'))
            self.assertTrue((app / '熊猫浏览器.app').is_dir())
            self.assertEqual(dmg, dist / (prefix + '-6'))
            self.assertEqual((dmg / 'panda.dmg').read_bytes(), b'packed')
            self.assertEqual(test_app, dist / 'panda-mac-arm64-154.0.8037.21-release-1')
            self.assertTrue((test_app / '熊猫浏览器.app').is_dir())
            self.assertEqual(test_dmg, dist / 'panda-mac-arm64-154.0.8037.21-release-2')
            self.assertEqual((test_dmg / 'panda.dmg').read_bytes(), b'packed')
            self.assertTrue(legacy.is_dir())
            self.assertFalse(list(dist.glob('.panda-package-*')))

    def test_macos_deliveries_keep_only_the_latest_two_per_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dist = root / 'dist'
            prefix = 'panda-mac-arm64-154.0.8037.21-release-prod'
            older = [dist / f'{prefix}-{n}' for n in range(1, 5)]
            for path in older:
                path.mkdir(parents=True)
            unrelated = dist / 'panda-mac-arm64-154.0.8037.21-release-1'
            unrelated.mkdir(parents=True)

            def package_native(command, _cwd):
                (Path(command[-1]) / 'panda').mkdir()

            with patch('package_panda_macos.F.run', side_effect=package_native):
                created = package_delivery(['package.py', 'Production', '--app'], root, None,
                                           dist, 'arm64', '154.0.8037.21', environment='prod')
                kept = package_delivery(['package.py', 'Production', '--app'], root, None,
                                        dist, 'arm64', '154.0.8037.21', environment='prod', keep=0)

            self.assertEqual(created, dist / (prefix + '-5'))
            self.assertFalse((dist / (prefix + '-1')).exists())
            self.assertFalse((dist / (prefix + '-2')).exists())
            self.assertFalse((dist / (prefix + '-3')).exists())
            self.assertTrue((dist / (prefix + '-4')).is_dir())
            self.assertEqual(kept, dist / (prefix + '-6'))
            # keep=0 保留全部历史，且不同身份（release 与 release-prod）互不影响。
            self.assertTrue((dist / (prefix + '-4')).is_dir())
            self.assertTrue((dist / (prefix + '-5')).is_dir())
            self.assertTrue(unrelated.is_dir())

    def test_delivery_keeps_directory_and_only_archives_on_request(self):
        for target_os, entry in [('linux', 'PandaBrowser'), ('win', 'PandaBrowser.exe')]:
            with self.subTest(target_os=target_os), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                identity = {'project': 'panda_desktop', 'os': target_os, 'arch': 'x64',
                            'version': '154.0.8037.21', 'variant': 'debug', 'env': 'prod'}
                output = root / 'out' / panda.delivery_base(identity)
                output.mkdir(parents=True)
                binary = output / entry
                binary.write_bytes(b'panda')
                binary.chmod(0o755)
                provenance = {'panda': 'fixture'}
                panda.seal(output, identity, provenance)
                args = argparse.Namespace(dist_dir=root / 'dist', keep=0, num=0, zip=False,
                                          no_netdisk=True)
                with patch.object(panda, 'desktop_provenance', return_value=provenance):
                    default = panda.package(args, output, identity, source_root=root)
                    args.zip = True
                    compressed = panda.package(args, output, identity, source_root=root)

                self.assertTrue(default.name.startswith(f'panda-{target_os}-x64-'))
                self.assertEqual((default / entry).read_bytes(), b'panda')
                self.assertFalse(default.with_suffix(default.suffix + '.zip').exists())
                self.assertEqual((compressed / entry).read_bytes(), b'panda')
                with zipfile.ZipFile(str(compressed) + '.zip') as archive:
                    member = archive.getinfo(f'{compressed.name}/{entry}')
                    self.assertEqual(archive.read(member), b'panda')
                    if os.name != 'nt':
                        self.assertTrue(member.external_attr >> 16 & 0o100)

    def test_linux_desktop_integration_uses_panda_entry_and_profile_icon(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            icon = root / 'ProductProfiles/panda/assets/logo.png'
            icon.parent.mkdir(parents=True)
            icon.write_bytes(b'panda-icon')
            payload = root / 'payload'
            payload.mkdir()

            panda.write_linux_desktop_integration(root, payload)

            desktop = (payload / 'browserbrowser.desktop.in').read_text(encoding='utf-8')
            installer = (payload / 'install-desktop.sh').read_text(encoding='utf-8')
            self.assertIn('StartupWMClass=PandaBrowser', desktop)
            self.assertIn('Icon=pandabrowser', desktop)
            mime = next(line for line in desktop.splitlines() if line.startswith('MimeType='))
            self.assertIn('application/pdf', mime.split(';'))
            self.assertIn('text/markdown', mime.split(';'))
            self.assertIn('DESKTOP_ID="browserbrowser.desktop"', installer)
            self.assertIn('$APP_DIR/PandaBrowser', installer)
            self.assertEqual((payload / 'pandabrowser.png').read_bytes(), b'panda-icon')


if __name__ == '__main__':
    unittest.main()
