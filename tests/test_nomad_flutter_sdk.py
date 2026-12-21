"""Offline Arupa deliveries for the two Flutter start commands."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build
import nomad_flutter as flutter
import nomad_flutter_sdk as sdk
from source_provenance import file_sha256


class FlutterSdkSyncTest(unittest.TestCase):
    version = "1.2.3.4"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dist = self.root / "local SDKs"
        self.project = self.root / "nomad_flutter"
        self.tools = self.project / "tools"
        self.tools.mkdir(parents=True)
        self.path = self.tools / "sdk-lock.json"
        self.old = {"deliveryId": "1.2.3.4+9", "abi": "1.60", "custom": "preserve"}
        self.mac = {"referenceCommit": "ref", "deliveryId": "1.2.3.4+10"}
        self.write(self.path, {"flutterVersion": "stable", "targets": {
            "win-x64": self.old, "mac-arm64": self.mac}})
        (self.tools / "sdk_target.py").write_text(
            "def sdk_target_from_lock(lock, target, arch):\n"
            "    return lock['targets'][target + '-' + arch]\n")

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def archive(folder, corrupt=None, omit=()):
        with zipfile.ZipFile(str(folder) + ".zip", "w") as archive:
            for path in folder.rglob("*"):
                if path.is_file() and path.relative_to(folder).as_posix() not in omit:
                    data = b"changed" if path.name == corrupt else path.read_bytes()
                    archive.writestr(path.relative_to(folder.parent).as_posix(), data)

    def append_unflagged(self, folder, raw_name, contents):
        """Insert the same unflagged name bytes in the local and central headers."""
        bundle = Path(str(folder) + ".zip")
        prefix = folder.name.encode("ascii") + b"/"
        placeholder = prefix + b"~" * len(raw_name)
        with zipfile.ZipFile(bundle, "a") as archive:
            archive.writestr(placeholder.decode("ascii"), contents)
        before = bundle.read_bytes()
        self.assertEqual(before.count(placeholder), 2)
        bundle.write_bytes(before.replace(placeholder, prefix + raw_name))

    def delivery(self, number, target="win", arch="x64", *, contents=b"kernel", marker=None,
                 identity=None, sandbox="a" * 64, documents=()):
        folder = self.dist / f"arupa-{target}-{arch}-{self.version}-static-{number}"
        kernel = folder / "kernel"
        kernel.mkdir(parents=True, exist_ok=True)
        (folder / "include").mkdir(exist_ok=True)
        (folder / "include/arupa_kernel_capi.h").write_text(
            "#define ARUPA_KERNEL_ABI_MAJOR 1\n#define ARUPA_KERNEL_ABI_MINOR 73\n")
        (kernel / ".arupa-delivery-id").write_text(marker or f"{self.version}+{number}")
        binaries = {"win": ["arupa_kernel.dll", "arupa_render.exe", "arupa_kernel_host.exe"],
                    "mac": ["libarupa_kernel.dylib", "arupa_render"],
                    "linux": ["libarupa_kernel.so", "arupa_render"]}[target]
        if target == "win":
            (kernel / ".arupa-sandbox-build-id").write_text(sandbox)
        for name in binaries:
            (kernel / name).write_bytes(contents + name.encode())
        for name in documents:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"manual")
        if target == "win":
            self.write(folder / "transfer-abi.json", {
                "sha256": file_sha256(kernel / "arupa_kernel.dll"),
                "childBootstrap": {"sandboxBuildId": sandbox}})
        self.write(folder / "source-provenance.json", {
            "schema": 2, "source": {"abi": "1.73"},
            "artifacts": {name: file_sha256(kernel / name) for name in binaries},
            "identity": {"project": "arupa_desktop", "os": identity or target, "arch": arch,
                         "link": "static", "version": self.version}})
        sums = folder / "SHA256SUMS.txt"
        sums.write_text("".join(f"{file_sha256(f)}  {f.relative_to(folder).as_posix()}\n"
                                for f in sorted(folder.rglob("*")) if f.is_file() and f != sums))
        self.archive(folder)
        return folder

    def sync(self, target="win", arch="x64"):
        selected, delivery = sdk.latest_sdk(self.dist, target, arch, self.version)
        sdk.sync_sdk(self.project, selected, target, arch, self.version, delivery)
        return sdk.select_sdk_lock(self.project, target, arch, self.version)

    def test_latest_numeric_target_and_same_number_rebuild(self):
        current = self.delivery(103)
        self.delivery(99)
        self.delivery(120, "linux")
        self.delivery(200, "mac", "arm64")
        for name in ("arupa-win-arm64-1.2.3.4-static-111", "arupa-win-x64-2.0.0.0-static-120",
                     "arupa-win-x64-1.2.3.4-static-300.tmp", "arupa-win-x64-1.2.3.4-dynamic-333"):
            (self.dist / name).mkdir()
        new = self.sync()
        self.assertEqual(new["deliveryId"], "1.2.3.4+103")
        self.assertEqual(new["abi"], "1.73")
        self.assertEqual(new["custom"], "preserve")
        self.assertEqual(new["defaultSdkPath"], ".tooling/sdks/" + current.name)
        archive = Path(str(current) + ".zip")
        self.assertEqual(new["archive"], {"name": archive.name, "size": archive.stat().st_size,
                                          "sha256": file_sha256(archive)})
        for filename, field in (("arupa_kernel.dll", "kernelSha256"), ("arupa_render.exe", "rendererSha256"),
                                ("arupa_kernel_host.exe", "hostSha256")):
            self.assertEqual(new[field], file_sha256(current / "kernel" / filename))
        self.assertEqual(new["sandboxBuildId"], "a" * 64)
        self.delivery(103, contents=b"rebuilt", sandbox="b" * 64)
        updated = self.sync()
        self.assertNotEqual(updated["kernelSha256"], new["kernelSha256"])
        self.assertNotEqual(updated["archive"]["sha256"], new["archive"]["sha256"])
        self.assertEqual(updated["sandboxBuildId"], "b" * 64)
        data = sdk.read_json(self.path)
        self.assertEqual(data["targets"]["mac-arm64"], self.mac)
        self.assertEqual(data["flutterVersion"], "stable")
        with patch.object(sdk.os, "replace") as replace:
            self.sync()
            replace.assert_not_called()

    def test_mac_and_linux_use_distinct_versions(self):
        self.delivery(107, "mac", "arm64")
        self.delivery(110, "linux", "arm64")
        self.delivery(115, "linux")
        self.sync("mac", "arm64")
        self.sync("linux", "arm64")
        self.sync("linux")
        records = sdk.read_json(self.path)["targets"]
        for key, number in (("mac-arm64", 107), ("linux-arm64", 110), ("linux-x64", 115)):
            self.assertEqual(records[key]["deliveryId"], f"{self.version}+{number}")
            self.assertNotIn("hostSha256", records[key])
        self.assertEqual(records["mac-arm64"]["referenceCommit"], "ref")
        self.assertEqual(records["win-x64"], self.old)

    def test_invalid_latest_never_overwrites_lock_or_falls_back(self):
        original = self.path.read_bytes()
        self.delivery(90)
        bad = self.delivery(91)
        (bad / "kernel/arupa_kernel.dll").write_bytes(b"damaged")
        with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
            self.sync()
        self.archive(self.delivery(92), corrupt="arupa_kernel.dll")
        with self.assertRaisesRegex(ValueError, "ZIP.*arupa_kernel.dll"):
            self.sync()
        self.delivery(93, marker="1.2.3.4+9")
        with self.assertRaisesRegex(ValueError, "ABI"):
            self.sync()
        self.delivery(94, identity="mac")
        with self.assertRaisesRegex(ValueError, "ABI"):
            self.sync()
        self.delivery(95, sandbox="invalid")
        with self.assertRaisesRegex(ValueError, "沙箱"):
            self.sync()
        (self.dist / "arupa-win-x64-1.2.3.4-static-96").mkdir()
        with self.assertRaisesRegex(ValueError, "96.*ZIP"):
            self.sync()
        self.assertEqual(self.path.read_bytes(), original)

    def test_sync_reads_standard_utf8_legacy_utf8_and_cp437_names(self):
        for number, (name, wire_encoding) in enumerate((
                ("docs/使用说明.md", None), ("docs/使用说明.md", "utf-8"),
                ("docs/£.txt", "cp437")), start=100):
            with self.subTest(name=name, wire_encoding=wire_encoding):
                folder = self.delivery(number, "mac", "arm64", documents=[name])
                if wire_encoding:
                    self.archive(folder, omit={name})
                    self.append_unflagged(folder, name.encode(wire_encoding), b"manual")
                lock = self.sync("mac", "arm64")
                original = self.path.read_bytes()
                sdk.check_delivery(folder, lock, "mac", "arm64", self.version)
                self.assertEqual(self.path.read_bytes(), original)

    def test_rejected_legacy_members_leave_lock_untouched(self):
        name = "docs/图.txt"
        wire = name.encode("utf-8")
        original = self.path.read_bytes()
        for number, (case, documented, omit, raw, data, error) in enumerate((
                ("invalid UTF-8", [], [], b"docs/\xff.txt", b"manual", "未登记"),
                ("unknown", [], [], wire, b"manual", "未登记"),
                ("duplicate", [name], [], wire, b"manual", "重复"),
                ("ambiguous", [name, wire.decode("cp437")], [name], wire, b"manual", "歧义"),
                ("wrong contents", [name], [name], wire, b"changed", "文件与清单不符")), start=100):
            with self.subTest(case=case):
                folder = self.delivery(number, "mac", "arm64", documents=documented)
                self.archive(folder, omit=omit)
                self.append_unflagged(folder, raw, data)
                with self.assertRaisesRegex(ValueError, error):
                    self.sync("mac", "arm64")
                self.assertEqual(self.path.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "POSIX SDK symlinks")
    def test_mismatched_mac_kernel_alias_never_updates_lock(self):
        folder = self.delivery(100, "mac", "arm64")
        (folder / "macKernel").symlink_to("kernel", target_is_directory=True)
        info = zipfile.ZipInfo(folder.name + "/macKernel")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(str(folder) + ".zip", "a") as bundle:
            bundle.writestr(info, b"include")
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "软链接不匹配"):
            self.sync("mac", "arm64")
        self.assertEqual(self.path.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "POSIX SDK packager")
    def test_posix_archive_writes_utf8_members_and_preserves_link_mode(self):
        name = "docs/使用说明.md"
        folder = self.delivery(100, "mac", "arm64", documents=[name])
        (folder / "macKernel").symlink_to("kernel", target_is_directory=True)
        (folder / "空目录").mkdir()
        binary = folder / "kernel/arupa_render"
        binary.chmod(0o755)
        packager = Path(__file__).resolve().parents[1] / "scripts/packaging/zip_arupa_desktop.py"
        bundle = Path(str(folder) + ".zip")
        for store_link in (True, False):
            with self.subTest(store_link=store_link):
                args = [sys.executable, str(packager), str(folder), str(bundle)]
                if store_link:
                    args.append("--store-symlinks")
                subprocess.run(args, check=True, capture_output=True)
                with zipfile.ZipFile(bundle) as archive:
                    root = folder.name + "/"
                    self.assertTrue(archive.getinfo(root).is_dir())
                    self.assertTrue(archive.getinfo(root + "空目录/").is_dir())
                    self.assertTrue(archive.getinfo(root + name).flag_bits & (1 << 11))
                    self.assertEqual(archive.read(root + name), b"manual")
                    mode = archive.getinfo(root + "kernel/arupa_render").external_attr >> 16
                    self.assertEqual(stat.S_IMODE(mode), 0o755)
                    if store_link:
                        link = archive.getinfo(root + "macKernel")
                        self.assertTrue(stat.S_ISLNK(link.external_attr >> 16))
                        self.assertEqual(archive.read(link), b"kernel")
                        self.assertNotIn(root + "macKernel/arupa_render", archive.namelist())
                    else:
                        self.assertEqual(archive.read(root + "macKernel/arupa_render"), binary.read_bytes())
                if store_link:
                    self.sync("mac", "arm64")

    def test_legacy_windows_pair_rolls_back_if_second_write_fails(self):
        tools = self.tools / "windows-package/tooling-lock.json"
        tools.parent.mkdir()
        self.write(self.path, {**self.mac, "windowsX64": self.old})
        self.write(tools, {"inno": {"version": 8}, "sdkArchive": {"name": "old.zip"}})
        self.delivery(103)
        old_files = [p.read_bytes() for p in (self.path, tools)]
        replace = os.replace

        def fail_second(source, dest):
            if dest == tools:
                raise PermissionError("read-only")
            replace(source, dest)

        with patch.object(sdk.os, "replace", side_effect=fail_second):
            with self.assertRaisesRegex(PermissionError, "read-only"):
                self.sync()
        self.assertEqual([p.read_bytes() for p in (self.path, tools)], old_files)
        record = self.sync()
        self.assertEqual(record["deliveryId"], "1.2.3.4+103")
        self.assertEqual(sdk.read_json(tools)["inno"], {"version": 8})
        self.assertEqual(sdk.read_json(tools)["sdkArchive"], record["archive"])
        self.assertEqual(sdk.read_json(self.path)["deliveryId"], self.mac["deliveryId"])

    def test_legacy_mac_and_linux_leave_other_targets_alone(self):
        self.write(self.path, {**self.mac, "windowsX64": self.old, "linuxX64": self.old})
        mac = self.delivery(106, "mac", "arm64")
        linux = self.delivery(98, "linux")
        self.sync("mac", "arm64")
        self.sync("linux")
        data = sdk.read_json(self.path)
        self.assertEqual(data["archiveSha256"], file_sha256(Path(str(mac) + ".zip")))
        self.assertEqual(data["linuxX64"]["archiveSha256"], file_sha256(Path(str(linux) + ".zip")))
        self.assertEqual(data["windowsX64"], self.old)

    def test_rejects_zip_replaced_during_verification(self):
        original = self.path.read_bytes()
        sdk_dir = self.delivery(103)
        archive = Path(str(sdk_dir) + ".zip")
        verify = sdk.provenance.kernel_delivery_provenance

        def repack(folder):
            result = verify(folder)
            with archive.open("ab") as stream:
                stream.write(b"changed")
            return result

        with patch.object(sdk.provenance, "kernel_delivery_provenance", side_effect=repack):
            with self.assertRaisesRegex(ValueError, "ZIP 已更改"):
                self.sync()
        self.assertEqual(self.path.read_bytes(), original)

    def test_concurrent_lock_edit_is_preserved(self):
        self.delivery(105)
        verify = sdk._verify

        def concurrent(*args):
            result = verify(*args)
            self.path.write_bytes(b'{"new": true}')
            return result

        with patch.object(sdk, "_verify", side_effect=concurrent):
            with self.assertRaisesRegex(ValueError, "同步期间"):
                self.sync()
        self.assertEqual(sdk.read_json(self.path), {"new": True})

    def test_sync_only_on_request_and_before_build(self):
        selected = self.delivery(108)
        original = self.path.read_bytes()
        args = ["nomad_flutter", "build", "package", "--dist-dir", str(self.dist)]
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "win"), \
                patch.object(build.F, "DRY_RUN", False), patch.object(build.platform, "machine", return_value="AMD64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "_build") as compile_app, redirect_stdout(io.StringIO()) as log, \
                redirect_stderr(io.StringIO()):
            self.assertEqual(build.main([*args, "--sync-sdk", "--dry-run"]), 0)
            self.assertIn(selected.name, log.getvalue())
            with self.assertRaises(SystemExit):
                build.main([*args, "--sync-sdk", "--delivery", str(selected)])
            with self.assertRaises(SystemExit):
                build.main([*args, "--sync-sdk", "--os", "mac", "--arch", "arm64"])
            with self.assertRaises(SystemExit):
                build.main([*args, "--delivery", str(selected)])
            self.assertEqual(self.path.read_bytes(), original)
            compile_app.assert_not_called()

            def check_build(root, args, identity, path, delivery, env):
                self.assertEqual(path, selected.resolve())
                self.assertEqual(delivery, "1.2.3.4+108")
                self.assertNotIn("NOMAD_IE_PROD_KEYS", env)
                lock = sdk.select_sdk_lock(self.project, "win", "x64", self.version)
                self.assertEqual(lock["deliveryId"], delivery)
                return "ok"

            compile_app.side_effect = check_build
            self.assertEqual(build.main([*args, "--sync-sdk"]), 0)
            compile_app.assert_called_once()


if __name__ == "__main__":
    unittest.main()
