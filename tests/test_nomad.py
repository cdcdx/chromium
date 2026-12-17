"""Browser adapter tests with local project/SDK fixtures; no external builds."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import build
import fetch
import nomad

VERSION = '1.2.3.4'


class NomadTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='nomad test ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for module, name, value in ((build, 'ROOT', self.root), (fetch, 'DRY_RUN', False),
                                    (fetch, 'WORKSPACE_ROOT', self.root)):
            setting = patch.object(module, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.args = build.build_parser().parse_args(['nomad_desktop', '--ver', VERSION, '--no-web', '--no-netdisk'])
        self.args.dist_dir = self.root / 'dist'

    def quiet(self, fn, *args, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return fn(*args, **kwargs)

    def browser_package_fixture(self, root, platform):
        identity = {'project': 'nomad_desktop', 'os': platform,
                    'arch': 'arm64' if platform == 'mac' else 'x64',
                    'version': VERSION, 'variant': 'release'}
        output = root / 'out' / nomad.delivery_base(identity)
        binary = {'mac': '逐风浏览器.app/Contents/MacOS/NomadBrowser',
                  'win': 'NomadBrowser.exe', 'linux': 'NomadBrowser'}[platform]
        target = output / binary
        target.parent.mkdir(parents=True)
        target.write_bytes(b'browser fixture')
        provenance = {'source': 'current', 'kernelDelivery': 'current'}
        nomad.seal(output, identity, provenance)
        self.args.dist_dir = root / 'dist'
        self.args.keep = 0
        return output, identity, provenance, binary

    def test_browser_packages_ignore_plugin_publishing_configuration(self):
        missing = str(self.root / 'not-present')
        empty = {name: '' for name in (
            'MIVPN_SIGNING_KEY_FILE', 'MIVPN_SIGNED_PACKAGE',
            'MIVPN_SIGNING_PUBLIC_KEY_FILE', 'MIVPN_PLUGIN_REVISION', 'MIVPN_OPENSSL')}
        configurations = [
            {},
            {'MIVPN_SIGNING_KEY_FILE': missing},
            {'MIVPN_SIGNED_PACKAGE': missing, 'MIVPN_SIGNING_PUBLIC_KEY_FILE': missing},
            {'MIVPN_SIGNING_KEY_FILE': missing, 'MIVPN_SIGNED_PACKAGE': missing},
            {'MIVPN_SIGNING_PUBLIC_KEY_FILE': missing, 'MIVPN_PLUGIN_REVISION': 'invalid',
             'MIVPN_OPENSSL': missing},
        ]
        for platform in ('mac', 'linux', 'win'):
            for index, configuration in enumerate(configurations):
                with self.subTest(platform=platform, configuration=index):
                    root = self.root / f'browser-only-{platform}-{index}'
                    output, identity, provenance, binary = self.browser_package_fixture(root, platform)
                    self.args.zip = True
                    self.args.dist_dir.mkdir()
                    existing = {'MiVPN-Plugin-developer.zip': b'independent plugin',
                                'MiVPN-Plugin-developer-SHA256SUMS.txt': b'independent checksums'}
                    for name, content in existing.items():
                        (self.args.dist_dir / name).write_bytes(content)

                    def run(command, *args, **kwargs):
                        # A Mac browser still verifies its own app signature.
                        # No plugin signer, verifier or OpenSSL may be invoked.
                        self.assertEqual(command[0], 'codesign')
                        return ''

                    with patch.dict(os.environ, {**empty, **configuration}), \
                         patch.object(nomad, 'desktop_provenance', return_value=provenance), \
                         patch.object(nomad, 'has_ditto', return_value=False), \
                         patch.object(nomad, 'inherit_published_permissions') as inherit, \
                         patch.object(fetch, 'run', side_effect=run) as external:
                        final = self.quiet(nomad.package, self.args, output, identity, source_root=root)
                    inherit.assert_called_once_with(final)
                    self.assertEqual((final / binary).read_bytes(), b'browser fixture')
                    with zipfile.ZipFile(str(final) + '.zip') as archive:
                        self.assertEqual(archive.read(final.name + '/' + binary), b'browser fixture')
                    self.assertEqual(existing, {p.name: p.read_bytes()
                        for p in self.args.dist_dir.glob('MiVPN-*')})
                    self.assertFalse((root / 'arupa_desktop').exists())
                    self.assertEqual(external.call_count, 1 if platform == 'mac' else 0)

    def test_browser_package_failure_preserves_previous_delivery(self):
        for platform, failure in (('linux', 'copy'), ('mac', 'codesign')):
            with self.subTest(platform=platform, failure=failure):
                root = self.root / f'failed-{platform}'
                output, identity, provenance, _ = self.browser_package_fixture(root, platform)
                previous = self.args.dist_dir / (nomad.delivery_base(identity) + '-1')
                previous.mkdir(parents=True)
                self.args.keep = 1
                with patch.object(nomad, 'desktop_provenance', return_value=provenance), \
                     patch.object(nomad, 'has_ditto', return_value=False), \
                     patch.object(fetch, 'run', side_effect=RuntimeError('codesign denied')), \
                     patch.object(nomad, 'copy_payload_tree', wraps=nomad.copy_payload_tree) as copy, \
                     patch.object(nomad.deliveries, 'prune') as prune:
                    if failure == 'copy':
                        copy.side_effect = RuntimeError('copy denied')
                    with self.assertRaisesRegex(RuntimeError, failure + ' denied'):
                        self.quiet(nomad.package, self.args, output, identity, source_root=root)
                prune.assert_not_called()
                self.assertTrue(previous.is_dir())

    def test_macos_package_adds_dmg_to_the_delivery_checksums(self):
        output, identity, provenance, binary = self.browser_package_fixture(self.root, 'mac')
        self.args.dmg = True

        def create(args, root, app, dmg, selected):
            self.assertEqual(app.parent, dmg.parent)
            self.assertEqual((app / 'Contents/MacOS/NomadBrowser').read_bytes(), b'browser fixture')
            dmg.write_bytes(b'signed installer fixture')

        with patch.object(nomad, 'desktop_provenance', return_value=provenance), \
             patch.object(nomad, 'has_ditto', return_value=False), \
             patch.object(nomad, 'build_nomad_dmg', side_effect=create) as build_dmg, \
             patch.object(fetch, 'run'):
            final = self.quiet(nomad.package, self.args, output, identity, source_root=self.root)
        build_dmg.assert_called_once()
        dmg = final / (final.name + '.dmg')
        self.assertEqual((final / binary).read_bytes(), b'browser fixture')
        self.assertIn(f'{nomad.digest(dmg)}  {dmg.name}', (final / 'SHA256SUMS.txt').read_text(encoding='utf-8'))
        self.assertEqual(list(output.glob('*.dmg')), [])

    def test_failed_dmg_does_not_publish_partial_delivery(self):
        output, identity, provenance, _ = self.browser_package_fixture(self.root, 'mac')
        self.args.dmg = True
        with patch.object(nomad, 'desktop_provenance', return_value=provenance), \
             patch.object(nomad, 'has_ditto', return_value=False), \
             patch.object(nomad, 'build_nomad_dmg', side_effect=RuntimeError('DMG fixture failure')), \
             patch.object(fetch, 'run'):
            with self.assertRaisesRegex(RuntimeError, 'DMG fixture failure'):
                self.quiet(nomad.package, self.args, output, identity, source_root=self.root)
        self.assertFalse(any(self.args.dist_dir.glob('nomad-*')))

    def test_linux_sandbox_installer_is_fail_closed(self):
        script = nomad.LINUX_SANDBOX_INSTALLER
        self.assertIn('chown root:root "$HELPER"', script)
        self.assertIn('chmod 4755 "$HELPER"', script)
        self.assertIn('owner=$owner mode=$mode', script)
        self.assertNotIn('ARUPA_UNSAFE_DISABLE_SANDBOX=1', script)

    def test_published_permissions_only_enable_inheritance_on_windows(self):
        target = self.root / 'published output'
        for windows, dry_run in ((True, False), (False, False), (True, True)):
            with self.subTest(windows=windows, dry_run=dry_run), \
                 patch.object(fetch, 'IS_WIN', windows), patch.object(fetch, 'DRY_RUN', dry_run), \
                 patch.object(fetch, 'run') as run:
                nomad.inherit_published_permissions(target)
                if windows and not dry_run:
                    run.assert_called_once_with(['icacls', str(target), '/inheritance:e'])
                else:
                    run.assert_not_called()

    def test_output_acl_failure_is_not_retried_as_a_failed_rename(self):
        payload = self.root / 'payload'
        payload.mkdir()
        (payload / 'file').write_bytes(b'fixture')
        output = self.root / 'output'
        with patch.object(nomad, 'inherit_published_permissions', side_effect=OSError('ACL failed')), \
             patch.object(nomad.os, 'rename', wraps=os.rename) as rename, \
             patch.object(nomad.shutil, 'copytree') as copy:
            with self.assertRaisesRegex(OSError, 'ACL failed'):
                nomad.save_output(payload, output)
        rename.assert_called_once()
        copy.assert_not_called()
        self.assertEqual((output / 'file').read_bytes(), b'fixture')

    def test_output_copy_fallback_also_inherits_destination_permissions(self):
        payload = self.root / 'payload'
        payload.mkdir()
        (payload / 'file').write_bytes(b'fixture')
        output = self.root / 'output'
        with patch.object(nomad.os, 'rename', side_effect=OSError('busy')), \
             patch.object(nomad.time, 'sleep'), \
             patch.object(nomad, 'inherit_published_permissions') as inherit:
            nomad.save_output(payload, output)
        inherit.assert_called_once_with(output)
        self.assertEqual((output / 'file').read_bytes(), b'fixture')

    def pc_fixture(self, target_os):
        folder = {'win': 'NomadBrowser.Avalonia', 'linux': 'NomadBrowser.Avalonia.Linux', 'mac': 'NomadBrowser.Avalonia.Mac'}[target_os]
        repo = self.root / 'nomad_desktop'
        for name in (folder, 'NomadBrowser.Updater', 'NomadBrowser.Windows.Updater'):
            project = repo / name / (name + '.csproj')
            project.parent.mkdir(parents=True, exist_ok=True)
            project.touch()
        delivery = self.root / 'kernel-delivery'
        (delivery / 'kernel').mkdir(exist_ok=True, parents=True)
        library = {'win': 'arupa_kernel.dll', 'mac': 'libarupa_kernel.dylib', 'linux': 'libarupa_kernel.so'}[target_os]
        (delivery / 'kernel' / library).touch()
        (delivery / 'kernel/.arupa-version').write_text(VERSION)
        if target_os == 'win':
            (delivery / 'kernel/arupa_render.exe').touch()
            (delivery / 'kernel/arupa_kernel_host.exe').touch()
            (delivery / 'kernel/.arupa-sandbox-build-id').write_text('a' * 64)
            (delivery / 'tools').mkdir(exist_ok=True)
            shutil.copy2(Path(nomad.__file__).resolve().parents[1] /
                         'arupa_desktop/tools/verify_transfer_delivery.py', delivery / 'tools')
        self.args.delivery = delivery

    @staticmethod
    def native_pe_fixture(names):
        """A PE export table sufficient for the delivery's static ABI gate."""
        data = bytearray(8192)
        data[:2] = b'MZ'
        struct.pack_into('<I', data, 0x3c, 0x80)
        data[0x80:0x84] = b'PE\0\0'
        struct.pack_into('<HH', data, 0x84, 0x8664, 1)
        struct.pack_into('<H', data, 0x94, 240)
        struct.pack_into('<H', data, 0x96, 0x0022)  # Executable image, not a DLL.
        struct.pack_into('<H', data, 0x98, 0x20b)
        struct.pack_into('<I', data, 0x98+16, 0x1800)
        struct.pack_into('<H', data, 0x98+68, 2)  # Windows GUI.
        struct.pack_into('<II', data, 0x98+112, 0x1000, 0x80)
        struct.pack_into('<IIII', data, 0x98+240+8, 4096, 0x1000, 4096, 0x200)
        struct.pack_into('<IIIII', data, 0x214, len(names), len(names), 0x1200, 0x1100, 0x1300)
        cursor = 0x600
        for i, name in enumerate(names):
            struct.pack_into('<I', data, 0x300+i*4, cursor-0x200+0x1000)
            struct.pack_into('<I', data, 0x400+i*4, 0x1800+i*16)
            struct.pack_into('<H', data, 0x500+i*2, i)
            encoded = name.encode()+b'\0'
            data[cursor:cursor+len(encoded)] = encoded
            cursor += len(encoded)
        return data

    def native_delivery_fixture(self):
        self.pc_fixture('win')
        required = ['arupa_kernel_transfer_runtime', 'arupa_kernel_set_ext_api_handler_ctx',
                    'arupa_kernel_respond_ext_api', 'arupa_free', 'arupa_kernel_abi_minor',
                    'arupa_kernel_create', 'arupa_subprocess_main']
        binary = self.native_pe_fixture(required)
        (self.args.delivery / 'kernel/arupa_kernel.dll').write_bytes(binary)
        (self.args.delivery / 'kernel/arupa_render.exe').write_bytes(self.native_pe_fixture([
            'arupa_bootstrap_sandbox_info_v1', 'arupa_bootstrap_sandbox_build_v1',
            'g_shared_section', 'g_sentinel_value_start', 'g_sentinel_value_end']))
        (self.args.delivery / 'kernel/arupa_kernel_host.exe').write_bytes(self.native_pe_fixture([
            'arupa_bootstrap_sandbox_info_v1', 'arupa_bootstrap_sandbox_build_v1',
            'g_shared_section', 'g_sentinel_value_start', 'g_sentinel_value_end']))
        return binary

    def test_windows_delivery_without_child_bootstrap_stops_before_managed_build(self):
        self.pc_fixture('win')
        (self.args.delivery / 'kernel/arupa_render.exe').unlink()
        with patch.object(nomad, 'prepare_dotnet') as dotnet:
            with self.assertRaisesRegex(RuntimeError, '子进程薄壳'):
                self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION,
                           self.root / 'output')
        dotnet.assert_not_called()

    def test_windows_renamed_apphost_fails_bootstrap_gate_before_managed_build(self):
        self.native_delivery_fixture()
        # The file name alone must never establish main-image kernel identity.
        (self.args.delivery / 'kernel/arupa_render.exe').write_bytes(self.native_pe_fixture([]))
        with patch.object(nomad, 'prepare_dotnet') as dotnet:
            with self.assertRaises(subprocess.CalledProcessError):
                self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION,
                           self.root / 'output')
        dotnet.assert_not_called()

    def test_windows_publish_preserves_nomad_entry_and_delivers_kernel_once(self):
        self.native_delivery_fixture()
        native_binary = b'Nomad-owned native entry fixture'
        kernel = self.args.delivery / 'kernel'
        (kernel / 'vcruntime140.dll').write_bytes(b'CRT dependency')
        (kernel / 'libEGL.dll').write_bytes(b'GPU dependency')
        stale_sdk = kernel / 'mivpn-sdk/old'
        stale_sdk.mkdir(parents=True)
        (stale_sdk / 'mivpn-browser.dll').write_bytes(b'stale SDK')
        repo = self.root / 'nomad_desktop'
        resources = repo / 'dist/Release/Resources'
        resources.mkdir(parents=True)
        (resources / 'index.html').write_text('WebUI')
        facade = repo / 'facade.dll'
        facade.write_bytes(b'x' * nomad.MIN_FACADE_BYTES)
        actual_run = fetch.run
        def fake_publish(command, cwd=None):
            if str(command[0]) == sys.executable:
                return actual_run(command, cwd, capture=True)
            target = Path(command[command.index('-o')+1])
            target.mkdir(parents=True, exist_ok=True)
            if Path(command[2]).name == 'NomadBrowser.Avalonia.csproj':
                for name in ('NomadBrowser.exe', 'NomadBrowser.dll', 'NomadBrowser.runtimeconfig.json',
                             'NomadBrowser.deps.json', 'hostfxr.dll', 'hostpolicy.dll', 'coreclr.dll'):
                    (target / name).write_bytes(b'managed publish fixture')
                # Publish retains the UI apphost and adds a separate native KernelHost.
                (target / 'arupa_kernel_host.exe').write_bytes(native_binary)
                for name in ('vcruntime140.dll',):
                    shutil.copy2(kernel / name, target / name)
        output = self.root / 'output'
        photon = self.root / 'photon-module'
        photon.mkdir()
        (photon / 'module.json').write_text('{"id":"photon"}')
        with patch.object(nomad, 'prepare_dotnet', return_value='dotnet'), \
             patch.object(nomad, 'refresh_kernel_facade', return_value=facade), \
             patch.object(nomad.netdisk, 'prepare', return_value=photon), \
             patch.object(nomad, 'inherit_published_permissions'), \
             patch.object(fetch, 'run', side_effect=fake_publish):
            self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION, output)
        self.assertEqual((output / 'NomadBrowser.exe').read_bytes(), b'managed publish fixture')
        self.assertEqual((output / 'Modules/Netdisk/module.json').read_bytes(), (photon / 'module.json').read_bytes())
        self.assertEqual((output / 'arupa_kernel_host.exe').read_bytes(), native_binary)
        self.assertEqual((output / 'vcruntime140.dll').read_bytes(), b'CRT dependency')
        self.assertFalse((output / 'libEGL.dll').exists())
        self.assertEqual((output / 'arupa-desktop/libEGL.dll').read_bytes(), b'GPU dependency')
        self.assertFalse((output / 'arupa_kernel.dll').exists())
        self.assertFalse((output / 'arupa-desktop/mivpn-sdk').exists())
        self.assertFalse((output / 'arupa-desktop/arupa_desktop.exe').exists())
        self.assertTrue((output / 'NomadBrowser.runtimeconfig.json').is_file())
        self.assertTrue((output / 'arupa-desktop/arupa_kernel.dll').is_file())

    def android_fixture(self):
        repo = self.root / 'nomad_android'
        repo.mkdir()
        (repo / 'gradlew').touch()
        for arch, abi in (('arm64', 'arm64-v8a'), ('x64', 'x86_64')):
            aar = repo / f'app/libs/kernel/{arch}/arupa-kernel.aar'
            aar.parent.mkdir(parents=True)
            with zipfile.ZipFile(aar, 'w') as archive:
                archive.writestr(f'jni/{abi}/libarupakernel.so', b'fixture')
        return repo

    def test_cli_routes_browser_matrix_without_gn(self):
        for target_os, arches in build.MATRIX.items():
            project = 'nomad_android' if target_os == 'android' else 'nomad_desktop'
            with patch.object(nomad, 'run') as run:
                self.quiet(build.main, [project, '--os', target_os, '--arch', 'all', '--ver', VERSION, '--dry-run'])
                self.assertEqual(run.call_args.args[1].env, 'test' if target_os == 'android' else 'prod')
                self.assertEqual(run.call_args.args[4], arches)
                self.assertEqual(run.call_args.args[6], {'build', 'package'})
        with patch.object(nomad, 'run') as run:
            self.quiet(build.main, ['nomad_desktop', '--os', 'macos', '--ver', VERSION, '--arch', 'x64',
                                    '--env', 'test', '--dry-run'])
            self.assertEqual(run.call_args.args[1].env, 'test')
            self.assertEqual(run.call_args.args[3], 'mac')

    def test_pc_publish_uses_requested_rid_and_platform(self):
        fetch.DRY_RUN = True
        self.args.no_netdisk = False
        for target_os in ('win', 'mac', 'linux'):
            self.pc_fixture(target_os)
            for arch in build.MATRIX[target_os]:
                with patch.object(fetch, 'run') as run:
                    self.quiet(nomad.desktop_build, self.root, self.args, target_os, arch, VERSION, self.root / 'out/result')
                commands = [list(map(str, call.args[0])) for call in run.call_args_list]
                main = next(cmd for cmd in commands if 'publish' in cmd)
                self.assertIn(f'{"osx" if target_os == "mac" else target_os}-{arch}', main)
                self.assertIn(f'-p:Platform={arch}', main)
                if target_os == 'mac':
                    self.assertIn('-p:MacConfiguration=Release', main)
                    self.assertIn('-p:MakeDebugAppBundle=false', main)
                    self.assertTrue(any(p.startswith('-p:NomadNetdiskModuleDirectory=') for p in main))
                if target_os == 'linux':
                    self.assertIn('-m:1', main)
                else:
                    self.assertNotIn('-m:1', main)
                expected = Path(nomad.__file__).resolve().parent.parent / 'build/nuget.config'
                for command in commands:
                    if 'publish' in command:
                        self.assertIn(f'-p:RestoreConfigFile={expected}', command)

    def test_custom_nuget_config_reaches_facade_and_all_publish_commands(self):
        """自定义 NuGet 配置必须传到每一条 publish 命令上。

        门面重建那条命令不在这里数：dry-run 只记日志、不发构建命令，它由
        tests/test_scripts.py::test_stale_facade_dll_is_rebuilt_from_the_delivery_sources
        直接断言（含 restore props 透传）。
        """
        self.pc_fixture('win')
        facade = self.args.delivery / 'dotnet/ArupaKernel.csproj'
        facade.parent.mkdir()
        facade.touch()
        self.args.nuget_config = self.root / 'private feed.config'
        self.args.nuget_config.write_text('<configuration/>')
        fetch.DRY_RUN = True
        with patch.object(fetch, 'run') as run:
            self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION, self.root / 'out')
        commands = [list(map(str, call.args[0])) for call in run.call_args_list]
        # Browser + its apply worker; the independent website downloader is not
        # part of an installed browser payload.
        self.assertEqual(len(commands), 2)
        self.assertFalse(any('NomadBrowser.Windows.Updater.csproj' in str(p)
                             for command in commands for p in command))
        self.assertTrue(all('publish' in command for command in commands))
        for command in commands:
            self.assertIn(f'-p:RestoreConfigFile={self.args.nuget_config.resolve()}', command)
        self.args.nuget_config.unlink()
        with patch.object(fetch, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'NuGet 配置不存在'):
                nomad.desktop_build(self.root, self.args, 'win', 'x64', VERSION, self.root / 'out')
            run.assert_not_called()

    def managed_facade_fixture(self, wrapper=('// 枚举/常量/探针见生成物 ArupaAbi.g.cs\n'
                                              'public sealed partial class ArupaKernel { }\n')):
        """造一份带 dotnet/ 门面与 include/ C 头的交付（默认是"生成式布局"的 wrapper）。"""
        self.pc_fixture('win')
        delivery = self.args.delivery
        (delivery / 'include').mkdir()
        (delivery / 'include/arupa_kernel_capi.h').write_text(self.CAPI_HEADER)
        dotnet = delivery / 'dotnet'
        dotnet.mkdir()
        (dotnet / 'ArupaBrowser.cs').write_text(wrapper)
        return dotnet

    CAPI_HEADER = (
        '#define ARUPA_KERNEL_ABI_MAJOR 1\n'
        '#define ARUPA_KERNEL_ABI_MINOR 35\n'
        'typedef enum ArupaInterceptAction {\n'
        '  ARUPA_INTERCEPT_SERVE_RESPONSE = 0,\n'
        '} ArupaInterceptAction;\n'
        '#define ARUPA_BROWSER_COMMAND_TOGGLE_FULLSCREEN 1\n'
        'typedef enum {\n'
        '  ARUPA_KERNEL_NOT_STARTED = 0,\n'
        '} ArupaKernelState;\n')

    def test_facade_generated_from_a_foreign_header_blocks_the_build(self):
        """门面生成物与交付自带 C 头不同源 → 构建期拒，别等到宿主编译撞 CS0117。

        2026-10-11 static-25 实证：旧交付一路"自洽"到浏览器编译才报
        "InterceptAction 未包含 BlockRequest 的定义"，每次内核更新都要重新查一遍。
        """
        dotnet = self.managed_facade_fixture()
        (dotnet / 'ArupaAbi.g.cs').write_text('// 另一份 C 头派生的\n')
        fetch.DRY_RUN = True
        with self.assertRaisesRegex(RuntimeError, 'arupa-facade'):
            self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION, self.root / 'out')

    def test_facade_derived_from_the_delivery_header_is_accepted(self):
        dotnet = self.managed_facade_fixture()
        import gen_arupa_desktop_abi
        gen_arupa_desktop_abi.write_generated(self.args.delivery / 'include/arupa_kernel_capi.h',
                                              dotnet / 'ArupaAbi.g.cs')
        fetch.DRY_RUN = True
        self.quiet(nomad.desktop_build, self.root, self.args, 'win', 'x64', VERSION, self.root / 'out')

    def test_android_both_abis_build_and_package_separately(self):
        repo = self.android_fixture()
        def fake_gradle(command, cwd):
            arch = next(value.split('=')[1] for value in command if str(value).startswith('-PkernelAbi='))
            abi = {'arm64': 'arm64-v8a', 'x64': 'x86_64'}[arch]
            apk = repo / 'app/build/outputs/apk/release/app.apk'
            apk.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(apk, 'w') as archive:
                archive.writestr(f'lib/{abi}/libarupakernel.so', b'fixture')
        with patch.object(fetch, 'run', side_effect=fake_gradle), \
             patch.object(nomad, 'prepare_android_sdk'), \
             patch.object(nomad, 'inherit_published_permissions'):
            self.quiet(nomad.run, self.root, self.args, 'nomad_android', 'android',
                       ('arm64', 'x64'), VERSION, {'build', 'package'})
        deliveries = sorted(self.args.dist_dir.iterdir())
        # 交付目录名：nomad-<os>-<arch>-<ver>-<release|debug>-<n>
        self.assertEqual([path.name for path in deliveries],
                         [f'nomad-android-arm64-{VERSION}-release-1',
                          f'nomad-android-x64-{VERSION}-release-1'])
        # 构建目录与交付目录同名（不含序号）
        for arch in ('arm64', 'x64'):
            self.assertTrue((self.root / f'out/nomad-android-{arch}-{VERSION}-release').is_dir())
        for path in deliveries:
            manifest = json.loads((path / 'build-manifest.json').read_text())
            nomad.validate_apk(path / 'app.apk', manifest['identity']['arch'])
            self.assertTrue((path / 'SHA256SUMS.txt').is_file())

    def test_mac_invalid_delivery_stops_before_web_and_publish(self):
        self.pc_fixture('mac')
        self.args.no_web = False
        with patch.object(nomad, 'prepare_dotnet', return_value='dotnet'), \
             patch.object(nomad, 'prepare_web_tools') as web, \
             patch.object(fetch, 'run', side_effect=RuntimeError('missing hyphen-data')) as run:
            with self.assertRaisesRegex(RuntimeError, 'missing hyphen-data'):
                nomad.desktop_build(self.root, self.args, 'mac', 'x64', VERSION, self.root / 'output')
        web.assert_not_called()
        self.assertEqual(run.call_count, 1)
        command = run.call_args.args[0]
        self.assertIn('-t:ValidateArupaDelivery', command)
        self.assertIn('-p:RuntimeIdentifier=osx-x64', command)

    def test_desktop_ninja_builds_hyphen_data(self):
        for target_os in ('win', 'mac', 'linux'):
            # arch/out 只对 arupa_android 有意义（arm64 才查 v8 快照目标），这里给了不参与。
            self.assertIn('//third_party/hyphenation-patterns:bundle_hyphen_data',
                          build.build_targets('arupa_desktop', target_os, 'x64', self.root / 'out'))

    def test_wrong_apk_and_changed_output_cannot_be_packaged(self):
        apk = self.root / 'bad.apk'
        with zipfile.ZipFile(apk, 'w') as archive:
            archive.writestr('lib/x86_64/native.so', b'fixture')
        with self.assertRaises(RuntimeError):
            nomad.validate_apk(apk, 'arm64')
        identity = {'project': 'test'}
        output = self.root / 'output'
        output.mkdir()
        (output / 'file').write_text('original')
        nomad.seal(output, identity)
        (output / 'file').write_text('modified')
        with self.assertRaises(RuntimeError):
            nomad.package(self.args, output, identity)
        self.assertFalse(self.args.dist_dir.exists())

    def test_dotnet_requires_sdk_and_checks_project_global_json(self):
        self.args.dotnet = '/custom/dotnet'
        repo = self.root / 'nomad_desktop'
        with patch.dict(os.environ, os.environ.copy()), patch.object(nomad.shutil, 'which', return_value='/custom/dotnet'), patch.object(nomad.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, '10.0.100\n', '')
            self.assertEqual(self.quiet(nomad.prepare_dotnet, self.args, repo), '/custom/dotnet')
            self.assertEqual(run.call_args.kwargs['cwd'], repo)
            sdk_root = str(Path('/custom/dotnet').resolve().parent)
            self.assertEqual(os.environ['DOTNET_ROOT'], sdk_root)
            self.assertTrue(os.environ['PATH'].startswith(sdk_root + os.pathsep))
            run.return_value = subprocess.CompletedProcess([], 1, '', 'SDK missing')
            with self.assertRaisesRegex(RuntimeError, 'Runtime'):
                nomad.prepare_dotnet(self.args, repo)

    def test_android_sdk_validation_environment_and_conflicts(self):
        repo = self.root / 'android'
        repo.mkdir()
        sdk = self.root / 'Android SDK'
        self.args.android_sdk = sdk
        with patch.dict(os.environ, {}, clear=True), patch.object(fetch, 'load_config', return_value={}):
            with self.assertRaisesRegex(RuntimeError, 'SDK 不完整'):
                nomad.prepare_android_sdk(self.args, repo)
            for name in ('platforms/android-36/android.jar', 'build-tools/36.0.0/aapt2'):
                path = sdk / name
                path.parent.mkdir(parents=True)
                path.touch()
            with patch.object(nomad.shutil, 'which', return_value=None):
                with self.assertRaisesRegex(RuntimeError, 'JDK'):
                    nomad.prepare_android_sdk(self.args, repo)
            with patch.object(nomad.shutil, 'which', return_value='/java'), patch.object(nomad.subprocess, 'run') as run:
                run.return_value = subprocess.CompletedProcess([], 0, '', 'java version')
                self.quiet(nomad.prepare_android_sdk, self.args, repo)
                self.assertEqual(os.environ['ANDROID_HOME'], str(sdk.resolve()))
                self.assertEqual(os.environ['ANDROID_SDK_ROOT'], str(sdk.resolve()))
            local = repo / 'local.properties'
            local.write_text('sdk.dir=/another/sdk\n')
            with self.assertRaisesRegex(RuntimeError, '不一致'):
                nomad.prepare_android_sdk(self.args, repo)
            self.assertEqual(local.read_text(), 'sdk.dir=/another/sdk\n')

    def test_dotnet_rejects_old_sdk_before_web_build(self):
        self.pc_fixture('mac')
        repo = self.root / 'nomad_desktop'
        project = repo / 'NomadBrowser.Avalonia.Mac/NomadBrowser.Avalonia.Mac.csproj'
        project.write_text('<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>')
        self.args.no_web = False
        with patch.object(nomad.shutil, 'which', return_value='/custom/dotnet'), \
             patch.object(nomad.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '6.0.301', '')), \
             patch.object(fetch, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'net10.0'):
                nomad.desktop_build(self.root, self.args, 'mac', 'x64', VERSION, self.root / 'out')
            run.assert_not_called()

    def test_web_selects_compatible_nvm_node_and_matching_npm(self):
        web = self.root / 'web'
        web.mkdir()
        (web / 'package.json').write_text('{"engines":{"node":">=22.6.0"}}')
        nvm = self.root / 'nvm'
        paths = []
        for version in ('20.5.1', '22.23.3'):
            folder = nvm / f'versions/node/v{version}/bin'
            folder.mkdir(parents=True)
            (folder / 'node').touch()
            (folder / 'npm').touch()
            paths.append(folder / 'node')
        with patch.dict(os.environ, {'NVM_DIR': str(nvm)}), \
             patch.object(fetch, 'IS_WIN', False), patch.object(fetch, 'load_config', return_value={}), \
             patch.object(nomad.shutil, 'which', return_value=str(paths[0])), \
             patch.object(nomad.subprocess, 'run', side_effect=[
                 subprocess.CompletedProcess([], 1, 'v20.5.1', ''),
                 subprocess.CompletedProcess([], 0, 'v22.23.3', '')]) as check, \
             patch.object(fetch, 'run') as run:
            self.assertEqual(self.quiet(nomad.prepare_web_tools, web), str(paths[1].parent / 'npm'))
            self.assertTrue(os.environ['PATH'].startswith(str(paths[1].parent) + os.pathsep))
            self.assertEqual(check.call_args.args[0][-1], '>=22.6.0')
            run.assert_called_once_with([paths[1].parent / 'npm', '--version'], web)

    def test_web_explicit_invalid_node_is_not_silently_replaced(self):
        web = self.root / 'web'
        web.mkdir()
        (web / 'package.json').write_text('{"engines":{"node":">=22.6.0"}}')
        with patch.object(fetch, 'load_config', return_value={'node_path': str(web / 'missing')}), \
             patch.object(fetch, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Node.js >=22.6.0'):
                nomad.prepare_web_tools(web)
            run.assert_not_called()
        fetch.DRY_RUN = True
        with patch.object(nomad.subprocess, 'run', side_effect=AssertionError('executed')):
            self.quiet(nomad.prepare_web_tools, web)

    def test_webui_install_command_is_resilient_and_uses_configured_mirror(self):
        web = self.root / 'web'
        web.mkdir()
        (web / 'package-lock.json').write_text('{}')
        with patch.object(fetch, 'load_config', return_value={'npm_registry': 'https://registry.npmmirror.com'}):
            command = list(map(str, nomad.npm_install_command('npm', web)))
        self.assertEqual(command[:2], ['npm', 'ci'])
        for flag in ('--no-audit', '--no-fund', '--prefer-offline', '--fetch-retries=5',
                     '--fetch-retry-maxtimeout=120000', '--fetch-timeout=600000',
                     '--registry=https://registry.npmmirror.com'):
            self.assertIn(flag, command)
        (web / 'package-lock.json').unlink()
        with patch.object(fetch, 'load_config', return_value={}):
            command = list(map(str, nomad.npm_install_command('npm', web)))
        self.assertEqual(command[:2], ['npm', 'install'])
        self.assertFalse([item for item in command if item.startswith('--registry=')])

    def test_half_installed_webui_modules_are_reinstalled_with_retry(self):
        self.args.no_web = False
        self.pc_fixture('linux')
        web = self.root / 'nomad_desktop/NomadWebUI/nomadwebui'
        web.mkdir(parents=True)
        (web / 'package.json').write_text('{}')
        (web / 'node_modules').mkdir()  # 中断残留：没有 npm 的成功标记
        fetch.DRY_RUN = True
        with patch.object(nomad, 'prepare_dotnet', return_value='dotnet'), \
             patch.object(nomad, 'prepare_web_tools', return_value='npm'), \
             patch.object(fetch, 'run') as run:
            self.quiet(nomad.desktop_build, self.root, self.args, 'linux', 'x64', VERSION, self.root / 'out')
        installs = [call for call in run.call_args_list
                    if list(map(str, call.args[0]))[1:2] == ['install']]
        self.assertEqual(len(installs), 1)
        self.assertTrue(installs[0].kwargs.get('retry'))
        (web / 'node_modules/.package-lock.json').write_text('{}')  # 装成功的标记
        with patch.object(nomad, 'prepare_dotnet', return_value='dotnet'), \
             patch.object(nomad, 'prepare_web_tools', return_value='npm'), \
             patch.object(fetch, 'run') as run:
            self.quiet(nomad.desktop_build, self.root, self.args, 'linux', 'x64', VERSION, self.root / 'out')
        self.assertFalse([call for call in run.call_args_list
                          if list(map(str, call.args[0]))[1:2] in (['ci'], ['install'])])

    def test_toolchain_dry_run_never_executes(self):
        fetch.DRY_RUN = True
        with patch.object(nomad.subprocess, 'run', side_effect=AssertionError('executed')):
            self.quiet(nomad.prepare_dotnet, self.args, self.root)
            self.quiet(nomad.prepare_android_sdk, self.args, self.root)

    def test_failed_rebuild_invalidates_old_manifest(self):
        output = self.root / f'out/nomad-android-arm64-{VERSION}-release'
        output.mkdir(parents=True)
        (output / 'build-manifest.json').write_text('{}')
        with patch.object(nomad, 'android_build', side_effect=RuntimeError('build failed')):
            with self.assertRaises(RuntimeError):
                nomad.run(self.root, self.args, 'nomad_android', 'android', ('arm64',), VERSION, {'build', 'package'})
        self.assertFalse((output / 'build-manifest.json').exists())
        self.assertFalse(self.args.dist_dir.exists())

    def test_rebuild_replaces_existing_output_by_rename_not_delete(self):
        # 产物目录已存在时只允许"改名搁置"：曾误用不存在的 os.delete，导致每次重建都崩。
        output = self.root / 'out/output'
        output.mkdir(parents=True)
        (output / 'stale.txt').write_text('old')
        payload = self.root / 'payload'
        payload.mkdir()
        (payload / 'NomadBrowser').write_text('new')
        self.quiet(nomad.save_output, payload, output)
        self.assertEqual((output / 'NomadBrowser').read_text(), 'new')
        trashed = list(output.parent.glob('output.trash-*'))
        self.assertEqual(len(trashed), 1)
        self.assertEqual((trashed[0] / 'stale.txt').read_text(), 'old')

    def test_linux_desktop_offers_both_document_viewers(self):
        repo = self.root / 'nomad_desktop'
        icon = repo / 'NomadBrowser.Avalonia/Assets/logo.png'
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b'nomad-icon')
        payload = self.root / 'payload'
        payload.mkdir()
        self.quiet(nomad.write_linux_desktop_integration, repo, payload)
        desktop = (payload / 'nomadbrowser.desktop.in').read_text(encoding='utf-8')
        mime = next(line for line in desktop.splitlines() if line.startswith('MimeType='))
        self.assertIn('application/pdf', mime.split(';'))
        self.assertIn('text/markdown', mime.split(';'))

    def test_linux_kernel_host_is_published_into_arupa_desktop(self):
        # OOP 宿主必须落在 arupa-desktop/（UI 侧按 <ArupaDir>/<exe> 探，chromium 还要同目录找 .pak）。
        repo = self.root / 'nomad_desktop'
        project = repo.joinpath(*nomad.LINUX_KERNELHOST_PROJ)
        project.parent.mkdir(parents=True)
        project.touch()
        kernel_dir = self.root / 'payload/arupa-desktop'
        kernel_dir.mkdir(parents=True)
        commands = []

        def fake_run(cmd, cwd=None, **kwargs):
            commands.append([str(item) for item in cmd])
            (kernel_dir / nomad.LINUX_KERNELHOST_EXE).write_text('apphost')

        with patch.object(fetch, 'run', side_effect=fake_run):
            self.quiet(nomad.publish_linux_kernelhost, repo, kernel_dir, 'dotnet', 'Release',
                       'linux-x64', ['-p:Platform=x64'])
        publish = commands[0]
        self.assertEqual(publish[:3], ['dotnet', 'publish', str(project)])
        self.assertIn('linux-x64', publish)
        self.assertIn('--self-contained', publish)
        self.assertIn('-p:Platform=x64', publish)
        self.assertEqual(publish[publish.index('-o') + 1], str(kernel_dir))
        exe = kernel_dir / nomad.LINUX_KERNELHOST_EXE
        self.assertTrue(os.access(exe, os.X_OK))

    def test_linux_kernel_host_project_and_apphost_are_required(self):
        with self.assertRaisesRegex(RuntimeError, 'KernelHost'):
            self.quiet(nomad.publish_linux_kernelhost, self.root / 'nomad_desktop',
                       self.root / 'kernel', 'dotnet', 'Release', 'linux-x64', [])
        repo = self.root / 'nomad_desktop'
        project = repo.joinpath(*nomad.LINUX_KERNELHOST_PROJ)
        project.parent.mkdir(parents=True)
        project.touch()
        with patch.object(fetch, 'run'), self.assertRaisesRegex(RuntimeError, '没有发布出来'):
            self.quiet(nomad.publish_linux_kernelhost, repo, self.root / 'kernel', 'dotnet',
                       'Release', 'linux-x64', [])

    def kernelhost_fixture(self, linux_extra=()):
        """两个 Host 工程的最小镜像：Mac 逐条列源，Linux glob Mac 目录 + 自己那份单文件清单。"""
        repo = self.root / 'nomad_desktop'
        for path, text in (
                ('NomadBrowser.Arupa/ArupaExtensionEventListeners.cs',
                 'namespace NomadBrowser.Arupa; public static class ArupaExtensionEventListeners { }'),
                ('Posix/KernelHostShared/KernelHostRuntimePaths.cs', 'class KernelHostRuntimePaths { }'),
                ('Mac/NomadBrowser.Mac.KernelHost/NativeExtensionHost.cs', 'class NativeExtensionHost { }')):
            source = repo / path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(text)
        mac = repo / 'Mac/NomadBrowser.Mac.KernelHost/NomadBrowser.Mac.KernelHost.csproj'
        mac.write_text('<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>\n'
                       '  <Compile Include="..\\..\\Posix\\KernelHostShared\\*.cs" />\n'
                       '  <Compile Include="..\\..\\NomadBrowser.Arupa\\ArupaExtensionEventListeners.cs" />\n'
                       '</ItemGroup></Project>', encoding='utf-8')
        linux = repo.joinpath(*nomad.LINUX_KERNELHOST_PROJ)
        linux.parent.mkdir(parents=True, exist_ok=True)
        linux.write_text('<Project Sdk="Microsoft.NET.Sdk"><ItemGroup>\n'
                         '  <Compile Include="..\\..\\Mac\\NomadBrowser.Mac.KernelHost\\**\\*.cs" '
                         'Exclude="..\\..\\Mac\\NomadBrowser.Mac.KernelHost\\bin\\**;'
                         '..\\..\\Mac\\NomadBrowser.Mac.KernelHost\\obj\\**" />\n'
                         '  <Compile Include="..\\KernelHostShared\\*.cs" />\n'
                         + ''.join(f'  <Compile Include="{item}" />\n' for item in linux_extra)
                         + '</ItemGroup></Project>', encoding='utf-8')
        return repo

    def test_linux_kernel_host_must_link_every_source_the_mac_host_links(self):
        # 回归（2026-10-16）：Mac 工程收了 ArupaExtensionEventListeners.cs 而 Linux 侧漏收 ——
        # Linux 上表现为 CS0103，报错位置却指向 Mac 目录下 glob 进来的共享源，很误导。
        # 门禁必须在构建入口就指名这个文件，而不是等宿主 publish 才炸。
        repo = self.kernelhost_fixture()
        with self.assertRaisesRegex(RuntimeError, 'ArupaExtensionEventListeners.cs'):
            self.quiet(nomad.check_kernelhost_source_parity, repo)
        # 补齐（glob 与逐条列指同一文件）后必须放行。
        self.kernelhost_fixture(linux_extra=[r'..\..\NomadBrowser.Arupa\ArupaExtensionEventListeners.cs'])
        with contextlib.redirect_stdout(io.StringIO()):
            nomad.check_kernelhost_source_parity(repo)

    def test_kernel_host_parity_skips_until_both_projects_exist(self):
        # 只取了 Windows 侧的树（没有 Host 工程）不该阻断构建：缺工程由 publish 那边拦。
        repo = self.root / 'nomad_desktop'
        repo.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            nomad.check_kernelhost_source_parity(repo)

    def test_windows_kernel_host_cannot_omit_shared_sources(self):
        repo = self.kernelhost_fixture(linux_extra=[r'..\..\NomadBrowser.Arupa\ArupaExtensionEventListeners.cs'])
        windows = repo.joinpath(*nomad.KERNELHOST_PROJ['win'])
        windows.parent.mkdir(parents=True)
        windows.write_text('<Project><ItemGroup><Compile Include="../../Mac/NomadBrowser.Mac.KernelHost/*.cs" /></ItemGroup></Project>')
        with self.assertRaisesRegex(RuntimeError, 'win missing:'):
            self.quiet(nomad.check_kernelhost_source_parity, repo)
        windows.write_text(repo.joinpath(*nomad.LINUX_KERNELHOST_PROJ).read_text().replace('../KernelHostShared/', '../../Posix/KernelHostShared/').replace('..\\KernelHostShared\\', '..\\..\\Posix\\KernelHostShared\\'))
        self.quiet(nomad.check_kernelhost_source_parity, repo)

    def test_desktop_build_gates_kernel_host_source_parity(self):
        self.pc_fixture('linux')
        fetch.DRY_RUN = True
        self.addCleanup(setattr, fetch, 'DRY_RUN', False)
        with patch.object(nomad, 'check_kernelhost_source_parity') as parity, patch.object(fetch, 'run'):
            self.quiet(nomad.desktop_build, self.root, self.args, 'linux', 'x64', VERSION,
                       self.root / 'out/nomad-linux-x64-1.2.3.4-release')
        parity.assert_called_once()

    def test_package_prunes_superseded_deliveries_and_keeps_two(self):
        identity = {'os': 'linux', 'arch': 'x64', 'version': VERSION, 'variant': 'release'}
        output = self.root / f'out/nomad-linux-x64-{VERSION}-release'
        output.mkdir(parents=True)
        (output / 'NomadBrowser').write_text('fixture')
        nomad.seal(output, identity)
        for number in (1, 2, 3):
            (self.args.dist_dir / f'nomad-linux-x64-{VERSION}-release-{number}').mkdir(parents=True)
        others = [self.args.dist_dir / f'arupa-linux-x64-{VERSION}-static-1',
                  self.args.dist_dir / f'nomad-linux-x64-{VERSION}-debug-1']
        for path in others:
            path.mkdir()
        self.quiet(nomad.package, self.args, output, identity)
        names = sorted(p.name for p in self.args.dist_dir.iterdir())
        self.assertIn(f'nomad-linux-x64-{VERSION}-release-3', names)      # 保留最近一份旧交付
        self.assertIn(f'nomad-linux-x64-{VERSION}-release-4', names)      # 本次打包
        self.assertNotIn(f'nomad-linux-x64-{VERSION}-release-1', names)
        self.assertNotIn(f'nomad-linux-x64-{VERSION}-release-2', names)
        for path in others:
            self.assertTrue(path.is_dir(), path)                          # 内核交付/其它 variant 不受影响

    def test_desktop_package_rejects_source_or_kernel_drift(self):
        identity = {'project': 'nomad_desktop', 'os': 'linux', 'arch': 'x64',
                    'version': VERSION, 'variant': 'release'}
        output = self.root / 'out' / nomad.delivery_base(identity)
        output.mkdir(parents=True)
        (output / 'NomadBrowser').write_text('fixture')
        nomad.seal(output, identity, {'source': 'before', 'kernelDelivery': 'before'})
        with patch.object(nomad, 'desktop_provenance', return_value={
                'source': 'after', 'kernelDelivery': 'before'}):
            with self.assertRaisesRegex(RuntimeError, '源码或内核交付已变化'):
                nomad.package(self.args, output, identity)
        self.assertFalse(self.args.dist_dir.exists())

    def test_desktop_package_nested_output_uses_explicit_source_root(self):
        identity = {'project': 'nomad_desktop', 'os': 'win', 'arch': 'x64',
                    'version': VERSION, 'variant': 'release'}
        isolated = self.root / 'out/hotfix/task'
        output = isolated / 'build/output'
        output.mkdir(parents=True)
        (output / 'NomadBrowser.exe').write_bytes(b'isolated browser fixture')
        provenance = {'source': 'current', 'kernelDelivery': 'current'}
        nomad.seal(output, identity, provenance)
        self.args.dist_dir = isolated / 'private-dist'
        self.args.zip = True
        with patch.object(nomad, 'desktop_provenance',
                          side_effect=lambda root, *_: provenance if root == self.root else {}) as capture, \
             patch.object(nomad, 'inherit_published_permissions') as inherit, \
             contextlib.redirect_stdout(io.StringIO()):
            final = nomad.package(self.args, output, identity, source_root=self.root)
        capture.assert_called_once_with(self.root, self.args, 'win', 'x64', VERSION)
        inherit.assert_called_once_with(final)
        self.assertTrue((final / 'NomadBrowser.exe').is_file())
        with zipfile.ZipFile(str(final) + '.zip') as archive:
            self.assertEqual(archive.read(final.name + '/NomadBrowser.exe'), b'isolated browser fixture')
        self.assertTrue(output.is_dir())
        with patch.object(nomad, 'desktop_provenance', return_value={'source': 'changed'}):
            with self.assertRaisesRegex(RuntimeError, '源码或内核交付已变化'):
                nomad.package(self.args, output, identity, source_root=self.root)

    def test_package_cleans_stale_leftovers_and_keep_zero_keeps_history(self):
        identity = {'os': 'linux', 'arch': 'x64', 'version': VERSION, 'variant': 'release'}
        output = self.root / f'out/nomad-linux-x64-{VERSION}-release'
        output.mkdir(parents=True)
        (output / 'NomadBrowser').write_text('fixture')
        nomad.seal(output, identity)
        junk = [output.parent / f'nomad-linux-x64-{VERSION}-release.trash-abcdef01',
                output.parent / '.publish-abc123',
                self.args.dist_dir / '.browser-package-zzy.trash-0f0f0f0f']
        for path in junk:
            path.mkdir(parents=True)
        history = self.args.dist_dir / f'nomad-linux-x64-{VERSION}-release-1'
        history.mkdir()
        self.args.keep = 0
        self.quiet(nomad.package, self.args, output, identity)
        for path in junk:
            self.assertFalse(path.exists(), path)
        self.assertTrue(history.is_dir())                                 # keep=0：只清残留，保留全部历史
        self.assertTrue((self.args.dist_dir / f'nomad-linux-x64-{VERSION}-release-2').is_dir())
        self.assertTrue(output.is_dir())                                  # 构建目录不是残留，不能被清

    def test_package_checksum_index_is_utf8_with_non_ascii_paths(self):
        identity = {'os': 'linux', 'arch': 'x64', 'version': VERSION, 'variant': 'release'}
        output = self.root / f'out/nomad-linux-x64-{VERSION}-release'
        output.mkdir(parents=True)
        (output / '逐风浏览器.txt').write_text('fixture', encoding='utf-8')
        nomad.seal(output, identity)
        self.quiet(nomad.package, self.args, output, identity)
        delivery = self.args.dist_dir / f'nomad-linux-x64-{VERSION}-release-1'
        sums = (delivery / 'SHA256SUMS.txt').read_text(encoding='utf-8')
        self.assertIn('逐风浏览器.txt', sums)

    def test_zip_preserves_symlinks_and_duplicate_delivery_is_rejected(self):
        output = self.root / 'browser-output'
        output.mkdir()
        (output / 'binary').write_text('fixture')
        if os.name != 'nt':
            (output / 'link').symlink_to('binary')
        identity = {'os': 'mac', 'arch': 'arm64', 'version': VERSION, 'variant': 'release'}
        nomad.seal(output, identity)
        self.args.zip = True
        self.args.num = 1
        delivery = f'nomad-mac-arm64-{VERSION}-release-1'
        self.quiet(nomad.package, self.args, output, identity)
        with zipfile.ZipFile(self.args.dist_dir / f'{delivery}.zip') as archive:
            if os.name != 'nt':
                info = archive.getinfo(f'{delivery}/link')
                self.assertEqual(info.external_attr >> 16 & 0o170000, 0o120000)
        with self.assertRaises(RuntimeError):
            nomad.package(self.args, output, identity)


if __name__ == '__main__':
    unittest.main()
