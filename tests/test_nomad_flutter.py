"""Offline tests for the Flutter entry point and sealed SDK selection."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build
import nomad_flutter as flutter
from source_provenance import file_sha256


class FlutterBuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "nomad_flutter"
        self.tools = self.project / "tools"
        (self.tools / "windows-package").mkdir(parents=True)
        self.version = "1.2.3.4"
        self.delivery = self.version + "+102"
        self.lock = {"deliveryId": self.delivery, "abi": "1.70"}
        self.sdk = self.root / "dist/arupa-mac-arm64-1.2.3.4-static-102"
        (self.sdk / "kernel").mkdir(parents=True)
        (self.sdk / "include").mkdir()
        marker = self.sdk / "kernel/.arupa-delivery-id"
        marker.write_text(self.delivery)
        (self.sdk / "include/arupa_kernel_capi.h").write_text(
            "#define ARUPA_KERNEL_ABI_MAJOR 1\n#define ARUPA_KERNEL_ABI_MINOR 70\n")
        (self.sdk / "source-provenance.json").write_text(json.dumps({
            "schema": 2, "source": {"abi": "1.70"},
            "artifacts": {marker.name: file_sha256(marker)},
            "identity": {"project": "arupa_desktop", "version": self.version,
                         "os": "mac", "arch": "arm64", "link": "static"},
        }))
        manifest = self.sdk / "SHA256SUMS.txt"
        manifest.write_text("".join(
            f"{file_sha256(f)}  {f.relative_to(self.sdk).as_posix()}\n"
            for f in self.sdk.rglob("*") if f.is_file()))
        self.zip = Path(str(self.sdk) + ".zip")
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.write(manifest, self.sdk.name + "/" + manifest.name)
        self.lock["archiveSha256"] = file_sha256(self.zip)
        self.write_lock()

    def write_lock(self):
        (self.tools / "sdk-lock.json").write_text(json.dumps({**self.lock, "windowsX64": self.lock}))
        (self.tools / "windows-package/tooling-lock.json").write_text(json.dumps({
            "sdkArchive": {"sha256": self.lock["archiveSha256"]}}))

    def check(self, target="mac", arch="arm64"):
        lock = flutter.select_sdk_lock(self.project, target, arch, self.version)
        flutter.check_delivery(self.sdk, lock, target, arch, self.version)

    def write_targets(self):
        # Root-only checkouts do not include the product. Supply its public
        # lock-reader interface so these tests exercise the build entry point.
        (self.tools / "sdk_target.py").write_text(
            "def sdk_target_from_lock(lock, os_name, arch):\n"
            "    key = os_name + '-' + arch\n"
            "    if key not in lock['targets']: raise ValueError(key)\n"
            "    return lock['targets'][key]\n")
        archive = {"name": self.zip.name, "size": self.zip.stat().st_size,
                   "sha256": self.lock["archiveSha256"]}
        record = {"deliveryId": self.delivery, "abi": "1.70", "archive": archive}
        (self.tools / "sdk-lock.json").write_text(json.dumps({"targets": {"mac-arm64": record}}))
        return record

    def test_target_lock_requires_its_own_archive_and_abi(self):
        record = self.write_targets()
        self.check()
        # Legacy records must never fill a gap in a new lock.
        path = self.tools / "sdk-lock.json"
        path.write_text(json.dumps({"targets": {"mac-arm64": record}, "windowsX64": self.lock}))
        with self.assertRaisesRegex(ValueError, "win-x64"):
            flutter.select_sdk_lock(self.project, "win", "x64", self.version)
        with self.assertRaisesRegex(ValueError, "mac-x64"):
            flutter.select_sdk_lock(self.project, "mac", "x64", self.version)
        for field, bad in (("name", "another.zip"), ("size", self.zip.stat().st_size + 1),
                           ("sha256", "0" * 64)):
            with self.subTest(field=field), patch.dict(record["archive"], {field: bad}):
                path.write_text(json.dumps({"targets": {"mac-arm64": record}}))
                with self.assertRaises(ValueError):
                    self.check()
        with patch.dict(record, {"abi": "1.71"}):
            path.write_text(json.dumps({"targets": {"mac-arm64": record}}))
            with self.assertRaisesRegex(ValueError, "ABI"):
                self.check()

    def test_legacy_windows_and_linux_use_their_own_records(self):
        path = self.tools / "sdk-lock.json"
        data = json.loads(path.read_text())
        data["windowsX64"]["abi"] = "1.71"
        data["linuxX64"] = {**self.lock, "abi": "1.68", "archiveSha256": "b" * 64}
        path.write_text(json.dumps(data))
        (self.tools / "windows-package/tooling-lock.json").write_text(json.dumps({
            "sdkArchive": {"name": "arupa-win-x64-1.2.3.4-static-102.zip",
                           "size": 17, "sha256": "a" * 64}}))
        for os_name, abi, digest in (("win", "1.71", "a"), ("linux", "1.68", "b")):
            lock = flutter.select_sdk_lock(self.project, os_name, "x64", self.version)
            self.assertEqual((lock["abi"], lock["archive"]["sha256"]), (abi, digest * 64))

    def test_only_matching_delivery_is_accepted(self):
        self.check()
        with self.assertRaises(ValueError):
            self.check("win", "x64")
        for key, bad in (("abi", "1.65"), ("deliveryId", self.version + "+101"),
                         ("archiveSha256", "0" * 64)):
            with self.subTest(key=key), patch.dict(self.lock, {key: bad}):
                self.write_lock()
                with self.assertRaises(ValueError):
                    self.check()

    def test_tamper_is_detected_even_when_zip_has_not_changed(self):
        (self.sdk / "kernel/.arupa-delivery-id").write_text("other")
        with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
            self.check()
        (self.sdk / "SHA256SUMS.txt").write_text("")
        with self.assertRaises(ValueError):
            self.check()

    def test_windows_local_tools_and_actual_output_are_checked(self):
        product = self.project / "apps/browser/build/windows/x64/runner/Release"
        kernel = product / "arupa/arupa-desktop"
        kernel.mkdir(parents=True)
        for name in ("arupa_kernel_host.exe", "arupa_render.exe", "arupa_kernel.dll", ".arupa-delivery-id"):
            source = self.sdk / "kernel" / name
            if not source.exists():
                source.write_text(name)
            folder = kernel.parent if name == "arupa_kernel_host.exe" else kernel
            (folder / name).write_bytes(source.read_bytes())
        jdk = self.project / ".tooling/jdk"
        for path in (jdk / "include/jni.h", jdk / "lib/jvm.lib"):
            path.parent.mkdir(parents=True)
            path.touch()
        with patch.object(flutter.shutil, "which", return_value="nuget"), \
                patch.object(flutter, "checked") as checked:
            env = {"PATH": ""}
            output = flutter.build_windows(self.project, self.sdk, env, "release")
            self.assertEqual(output, product / "ZhufengBrowser.exe")
            self.assertEqual(env["JAVA_HOME"], str(jdk))
            self.assertEqual(checked.call_args.args[0][1:],
                             ["tools/drive_sdk.py", "build", "windows", "--mode", "release"])
            (kernel / "arupa_kernel.dll").write_text("old dll")
            env["JAVA_HOME"] = "configured"
            with self.assertRaisesRegex(ValueError, "arupa_kernel.dll"):
                flutter.build_windows(self.project, self.sdk, env, "release")
            self.assertEqual(env["JAVA_HOME"], "configured")

    def test_windows_permissions_follow_replaced_outputs_even_on_build_failure(self):
        app = self.project / "apps/browser"
        runtime = self.project / ".runtime/windows-x64/arupa"
        config = app / ".dart_tool/package_config.json"
        record = app / "build/windows/x64/runner/Release.drive.json"
        for path in (config, record):
            path.parent.mkdir(parents=True)
            path.write_text("previous")

        def build_step(command, *args, **kwargs):
            if command[1] == "tools/build-windows-runtime.py":
                runtime.mkdir(parents=True, exist_ok=True)
            if command[1] == "tools/drive_sdk.py":
                temporary = config.with_suffix(".tmp")
                temporary.write_text("restored")
                temporary.replace(config)
                if fail:
                    raise subprocess.CalledProcessError(1, command)
                temporary = record.with_suffix(".tmp")
                temporary.write_text("new")
                temporary.replace(record)

        with patch.object(flutter.shutil, "which", return_value="nuget"), \
                patch.object(flutter, "checked", side_effect=build_step), \
                patch.object(flutter.nomad, "inherit_published_permissions") as inherit:
            fail = True
            with self.assertRaises(subprocess.CalledProcessError):
                flutter.build_windows(self.project, self.sdk, {"PATH": ""}, "release")
            self.assertEqual([c.args[0] for c in inherit.call_args_list], [runtime, config])
            inherit.reset_mock()
            fail = False
            with patch.object(flutter.provenance, "file_sha256", return_value="ok"):
                flutter.build_windows(self.project, self.sdk, {"PATH": ""}, "release")
            self.assertEqual([c.args[0] for c in inherit.call_args_list], [config, record])

    @unittest.skipUnless(os.name == "nt", "Windows workspace lock")
    def test_windows_build_waits_for_other_entry_and_releases_on_error(self):
        child = """
import sys
from pathlib import Path
import nomad_flutter
with nomad_flutter.build_lock(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-c", child, str(self.root)],
                              cwd=Path(flutter.__file__).parent, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True) as other:
            try:
                self.assertEqual(other.stdout.readline().strip(), "locked")
                def release_other(_):
                    other.stdin.close()
                    self.assertEqual(other.wait(timeout=10), 0)
                with patch.object(flutter.time, "sleep", side_effect=release_other) as wait:
                    with self.assertRaisesRegex(ValueError, "failed build"):
                        with flutter.build_lock(self.root):
                            wait.assert_called_once()
                            raise ValueError("failed build")
                    with flutter.build_lock(self.root):
                        wait.assert_called_once()
            finally:
                other.stdin.close()

    @unittest.skipIf(os.name == "nt", "POSIX workspace lock")
    def test_posix_builds_share_runner_lock(self):
        import fcntl
        lock = self.root / "out/nomad_flutter.lock"
        with flutter.build_lock(self.root), lock.open("a+b") as other:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with lock.open("a+b") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def preview(self, *args):
        out = io.StringIO()
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "DRY_RUN", False), \
                patch.object(build.F, "HOST_OS", "mac"), patch.object(build.platform, "machine", return_value="arm64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(build.main(["nomad_flutter", *args, "--dry-run"]), 0)
        return out.getvalue()

    def test_defaults_and_explicit_configuration(self):
        self.assertIn("mac/arm64 debug SIT", self.preview("--os", "mac"))
        self.assertIn("win/x64 release SIT", self.preview("build", "--os", "win"))
        self.assertIn("mac/arm64 release SIT", self.preview("--os", "mac", "--variant", "release"))
        self.assertIn("arupa-win-x64-1.2.3.4-static-102", self.preview("--os", "win"))
        for target in ("mac", "win"):
            for mode in ("debug", "release"):
                with self.subTest(target=target, mode=mode):
                    result = self.preview("build", "package", "--os", target, "--variant", mode, "--env", "prod")
                    self.assertIn(f"{mode} PROD SDK", result)
                    self.assertIn(f"-{mode}-prod-<n>", result)

    def test_production_keys_resolved_before_sdk_sync(self):
        keys = self.project / "secrets/ie-dns-client.json"
        keys.parent.mkdir()
        keys.touch()
        with patch.dict(os.environ):
            os.environ.pop("NOMAD_IE_PROD_KEYS", None)
            self.assertEqual(flutter.build_environment(self.project, "prod")["NOMAD_IE_PROD_KEYS"], str(keys.resolve()))
            self.assertNotIn("NOMAD_IE_PROD_KEYS", flutter.build_environment(self.project, "test"))
            original_cwd = Path.cwd()
            try:
                os.chdir(self.project)
                os.environ["NOMAD_IE_PROD_KEYS"] = "tools/sdk-lock.json"
                explicit = flutter.build_environment(self.project, "prod")
            finally:
                os.chdir(original_cwd)
            self.assertEqual(explicit["NOMAD_IE_PROD_KEYS"], str((self.tools / "sdk-lock.json").resolve()))
            os.environ["NOMAD_IE_PROD_KEYS"] = str(self.root / "missing-file")
            with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "mac"), \
                    patch.object(build.platform, "machine", return_value="arm64"), \
                    patch.object(build.F, "chromium_version", return_value=self.version), \
                    patch.object(flutter, "latest_sdk", return_value=(self.sdk, self.delivery)), \
                    patch.object(flutter, "sync_sdk") as sync, patch.object(flutter, "_build") as compile_app, \
                    redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                build.main(["nomad_flutter", "build", "--env", "prod", "--sync-sdk"])
            self.assertIn("NOMAD_IE_PROD_KEYS", error.getvalue())
            sync.assert_not_called()
            compile_app.assert_not_called()

    def test_cli_uses_each_platforms_unified_archive(self):
        mac = self.write_targets()
        targets = {"mac-arm64": mac}
        for key, number in (("win-x64", 107), ("linux-x64", 104), ("linux-arm64", 105)):
            targets[key] = {"deliveryId": f"{self.version}+{number}", "abi": "2.1",
                            "archive": {"name": f"arupa-{key}-{self.version}-static-{number}.zip",
                                        "size": 20, "sha256": "1" * 64}}
        (self.tools / "sdk-lock.json").write_text(json.dumps({"targets": targets}))
        (self.tools / "windows-package/tooling-lock.json").unlink()
        for key, record in targets.items():
            target, arch = key.split("-")
            with self.subTest(key=key):
                self.assertIn(record["archive"]["name"][:-4],
                              self.preview("build", "--os", target, "--arch", arch))

    def test_native_linux_arm_bundle_uses_the_selected_sdk_and_arch(self):
        record = self.write_targets()
        archive = f"arupa-linux-arm64-{self.version}-static-102"
        record["archive"]["name"] = archive + ".zip"
        (self.tools / "sdk-lock.json").write_text(json.dumps({"targets": {"linux-arm64": record}}))
        sdk = self.root / "dist" / archive
        kernel = sdk / "kernel"
        kernel.mkdir(parents=True)
        for name in ("libarupa_kernel.so", "arupa_render", ".arupa-delivery-id"):
            (kernel / name).write_text(name)
        bundle = self.project / "apps/browser/build/linux/arm64/release/bundle"
        shutil.copytree(kernel, bundle / "data/arupa/kernel")
        (bundle / "browser").write_bytes(b"runner")
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "linux"), \
                patch.object(build.platform, "machine", return_value="aarch64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "check_delivery") as preflight, patch.object(flutter, "checked") as command:
            self.assertEqual(build.main(["nomad_flutter", "build", "--arch", "arm64",
                                         "--dist-dir", str(self.root / "dist")]), 0)
            preflight.assert_called_once_with(sdk.resolve(), record, "linux", "arm64", self.version)
            self.assertEqual(command.call_args.args[2]["ARUPA_TARGET_ARCH"], "arm64")

    def test_foreign_cpu_is_never_used_to_label_a_native_build(self):
        self.write_targets()
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "mac"), \
                patch.object(build.platform, "machine", return_value="x86_64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "build_mac") as mac:
            for flags, reason in (([], "构建器不支持 mac/x64"),
                                  (["--arch", "arm64"], "需要对应系统和架构的宿主")):
                with self.subTest(flags=flags), redirect_stderr(io.StringIO()) as error:
                    with self.assertRaises(SystemExit):
                        build.main(["nomad_flutter", "build", *flags])
                    self.assertIn(reason, error.getvalue())
            mac.assert_not_called()

    def test_flutter_delivery_preview(self):
        for platform, name in (("mac", "nomad-flutter-mac-arm64-1.2.3.4-debug"),
                               ("win", "nomad-flutter-win-x64-1.2.3.4-release")):
            with self.subTest(platform=platform):
                self.assertIn(name + "-<n>", self.preview("build", "package", "--os", platform))
                self.assertNotIn(name, self.preview("build", "--os", platform))

    def test_windows_delivery_includes_runtime_and_has_its_own_sequence(self):
        release = self.project / "runner/Release"
        (release / "data").mkdir(parents=True)
        exe = release / "ZhufengBrowser.exe"
        exe.write_bytes(b"exe")
        (release / "data/app.so").write_bytes(b"app")
        dist = self.root / "dist"
        desktop = dist / "nomad-win-x64-1.2.3.4-release-7"
        desktop.mkdir()
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "win"), \
                patch.object(build.platform, "machine", return_value="AMD64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "check_delivery"), patch.object(flutter, "build_windows", return_value=exe) as compile_app, \
                patch.dict(os.environ, NOMAD_IE_PROD_KEYS=str(self.tools / "sdk-lock.json")):
            for number in (1, 2):
                self.assertEqual(build.main(["nomad_flutter", "build", "package", "--dist-dir", str(dist)]), 0)
                final = dist / f"nomad-flutter-win-x64-1.2.3.4-release-{number}"
                self.assertEqual((final / exe.name).read_bytes(), b"exe")
                self.assertEqual((final / "data/app.so").read_bytes(), b"app")
                self.assertIn(file_sha256(exe), (final / "SHA256SUMS.txt").read_text())
                identity = json.loads((final / "build-manifest.json").read_text())["identity"]
                self.assertEqual(identity["project"], "nomad_flutter")
                self.assertEqual(identity["env"], "test")
                self.assertNotIn("NOMAD_IE_PROD_KEYS", compile_app.call_args.args[2])
            self.assertEqual(build.main(["nomad_flutter", "build", "package", "--env", "prod", "--dist-dir", str(dist)]), 0)
            prod = dist / "nomad-flutter-win-x64-1.2.3.4-release-prod-1"
            self.assertEqual(json.loads((prod / "build-manifest.json").read_text())["identity"]["env"], "prod")
            self.assertEqual(compile_app.call_args.args[2]["NOMAD_IE_PROD_KEYS"], str((self.tools / "sdk-lock.json").resolve()))
        self.assertTrue(desktop.exists())
        self.assertEqual([p.name for p in release.iterdir() if p.is_file()], [exe.name])

    def test_mac_delivery_only_includes_the_current_app(self):
        app = self.project / "dist/ZhufengBrowser.app"
        app.mkdir(parents=True)
        (app / "binary").write_bytes(b"mac")
        (app.parent / "old.app").mkdir()
        dist = self.root / "custom"
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "mac"), \
                patch.object(build.platform, "machine", return_value="arm64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "check_delivery"), patch.object(flutter, "build_mac", return_value=app), \
                patch.object(build.F, "run") as run, patch("nomad.has_ditto", return_value=False):
            self.assertEqual(build.main(["nomad_flutter", "build", "package", "--dist-dir", str(dist)]), 0)
        final = dist / "nomad-flutter-mac-arm64-1.2.3.4-debug-1"
        self.assertEqual((final / app.name / "binary").read_bytes(), b"mac")
        self.assertFalse((final / "old.app").exists())
        self.assertIn("codesign", [c.args[0][0] for c in run.call_args_list])

    def test_failed_flutter_build_never_packages_the_previous_runner(self):
        release = self.project / "apps/browser/build/windows/x64/runner/Release"
        release.mkdir(parents=True)
        (release / "ZhufengBrowser.exe").write_bytes(b"old")
        failure = subprocess.CalledProcessError(23, "flutter")
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "win"), \
                patch.object(build.platform, "machine", return_value="AMD64"), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "check_delivery"), patch.object(flutter, "build_windows", side_effect=failure), \
                patch.object(flutter, "package") as package:
            self.assertEqual(build.main(["nomad_flutter", "build", "package"]), 23)
            package.assert_not_called()

    def test_online_drive_head_uses_cached_checkout_and_restores_original_lock(self):
        old, new = "a" * 40, "b" * 40
        app = self.project / "apps/browser"
        app.mkdir(parents=True)
        (app / "pubspec.yaml").write_text("name: browser")
        lock = app / "pubspec.lock"
        def snapshot(commit):
            return f"  drive:\n    resolved-ref: {commit}\n  unrelated:\n    resolved-ref: {old}\n"
        lock.write_text(snapshot(old))
        cache = self.root / "cache"
        (cache / "git" / ("photon-flutter-" + new) / ".git").mkdir(parents=True)
        env = {"PUB_CACHE": str(cache), "FLUTTER_ROOT": str(self.root), "NOMAD_PUB_OFFLINE": "1"}
        drive = SimpleNamespace(APP=app, PACKAGE="drive", source=lambda: ("mock", "pc"),
                                _drive_packages=lambda data: {"drive": data.decode().splitlines()[1].split()[-1]})
        remote = subprocess.CompletedProcess([], 0, stdout=new + "\trefs/heads/pc\n")
        with patch.object(flutter.subprocess, "run", return_value=remote), patch.object(flutter, "checked") as run:
            with self.assertRaisesRegex(ValueError, "build failed"):
                with flutter.cached_windows_drive(drive, env):
                    self.assertEqual(lock.read_text(), snapshot(new))
                    self.assertEqual(run.call_args.args[0][1:], ["pub", "get", "--offline"])
                    raise ValueError("build failed")
            self.assertEqual(lock.read_text(), snapshot(old))
            with flutter.cached_windows_drive(drive, env):
                # Another workspace command has already restored the exact original.
                lock.write_text(snapshot(old))
            self.assertEqual(lock.read_text(), snapshot(old))
            with self.assertRaisesRegex(ValueError, "pubspec.lock"):
                with flutter.cached_windows_drive(drive, env):
                    lock.write_text("concurrent edit")
            self.assertEqual(lock.read_text(), "concurrent edit")

    def test_new_drive_commit_is_checked_out_before_pub_resolution(self):
        app = self.project / "apps/browser"
        app.mkdir(parents=True)
        (app / "pubspec.yaml").write_text("name: browser")
        old, new = "1" * 40, "2" * 40
        lock = app / "pubspec.lock"
        lock.write_text(f"  drive:\n    resolved-ref: {old}\n")
        cache = self.root / "empty cache"
        env = {"PUB_CACHE": str(cache), "FLUTTER_ROOT": str(self.root)}
        drive = SimpleNamespace(APP=app, PACKAGE="drive", source=lambda: ("mock", "pc"),
                                _drive_packages=lambda data: {"drive": data.decode().split()[-1]})
        remote = subprocess.CompletedProcess([], 0, stdout=new + "\trefs/heads/pc\n")
        with patch.object(flutter.subprocess, "run", return_value=remote), \
                patch.object(flutter, "ensure_drive_checkout") as checkout, patch.object(flutter, "checked") as run:
            with flutter.cached_windows_drive(drive, env):
                checkout.assert_called_once_with(cache, "mock", "pc", new, env)
                self.assertIn(new, lock.read_text())
                self.assertIn("get", run.call_args.args[0])
                self.assertEqual(env["NOMAD_PUB_OFFLINE"], "1")
            self.assertIn(old, lock.read_text())
            checkout.side_effect = ValueError("checkout failed")
            with self.assertRaisesRegex(ValueError, "checkout failed"):
                with flutter.cached_windows_drive(drive, env):
                    self.fail("should not enter pub upgrade")
            self.assertIn(old, lock.read_text())

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    def test_windows_plugin_junctions_only_link_known_packages(self):
        app = self.project / "apps/browser"
        app.mkdir(parents=True)
        cache = self.root / "pub"
        source = cache / "git/drive/plugin"
        source.mkdir(parents=True)
        (source / "pubspec.yaml").touch()
        spec = app / ".flutter-plugins-dependencies"
        plugin = {"name": "example", "path": str(source)}
        spec.write_text(json.dumps({"plugins": {"windows": [plugin]}}))
        self.assertTrue(flutter.create_plugin_junctions(self.project, cache))
        link = app / "windows/flutter/ephemeral/.plugin_symlinks/example"
        self.assertTrue(link.samefile(source))
        self.assertFalse(flutter.create_plugin_junctions(self.project, cache))
        plugin["name"] = "../escape"
        spec.write_text(json.dumps({"plugins": {"windows": [plugin]}}))
        with self.assertRaises(ValueError):
            flutter.create_plugin_junctions(self.project, cache)

    def test_only_retries_missing_symlink_privilege_once(self):
        env = dict(os.environ, PUB_CACHE=str(self.root / "cache"))
        command = [sys.executable, "-c", "print('Building with plugins requires symlink support.'); exit(1)"]
        with patch.object(flutter, "create_plugin_junctions", return_value=True) as repair, \
                patch.object(flutter.subprocess, "run") as retry:
            flutter.checked(command, self.project, env, retry_plugin_links=True)
            repair.assert_called_once_with(self.project, self.root / "cache")
            retry.assert_called_once_with(command, cwd=self.project, env=env, check=True)
            with self.assertRaises(subprocess.CalledProcessError) as error:
                flutter.checked([sys.executable, "-c", "raise SystemExit(17)"], self.project, env,
                                retry_plugin_links=True)
            self.assertEqual(error.exception.returncode, 17)
            self.assertEqual(retry.call_count, 1)
            self.assertEqual(repair.call_count, 1)

    def test_failed_git_clone_does_not_leave_a_partial_checkout(self):
        cache = self.root / "empty cache"
        with patch.object(flutter.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaisesRegex(ValueError, "无法准备网盘"):
                flutter.ensure_drive_checkout(cache, "mock", "pc", "1" * 40, {})
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["git", "clone"])
        self.assertEqual(command[command.index("--branch") + 1], "pc")
        self.assertEqual(list((cache / "git").iterdir()), [])

    def test_cached_checkout_does_not_hide_a_stale_pub_mirror(self):
        cache = self.root / "pub"
        url, commit = "mock", "1" * 40
        mirror = cache / "git/cache" / ("photon-flutter-" + hashlib.sha1(url.encode()).hexdigest())
        mirror.mkdir(parents=True)
        (cache / "git" / ("photon-flutter-" + commit) / ".git").mkdir(parents=True)
        ok = subprocess.CompletedProcess([], 0)
        missing = subprocess.CompletedProcess([], 1)
        with patch.object(flutter.subprocess, "run", side_effect=[missing, ok, ok]) as git:
            flutter.ensure_drive_checkout(cache, url, "pc", commit, {})
            calls = [call.args[0] for call in git.call_args_list]
            self.assertEqual([cmd[3] for cmd in calls], ["cat-file", "fetch", "cat-file"])
            self.assertTrue(all(cmd[2] == mirror for cmd in calls))
            self.assertIn("refs/heads/pc:refs/heads/pc", calls[1])
        with patch.object(flutter.subprocess, "run", side_effect=[missing, ok, missing]):
            with self.assertRaisesRegex(ValueError, "Git 镜像"):
                flutter.ensure_drive_checkout(cache, url, "pc", commit, {})
        with patch.object(flutter.subprocess, "run", return_value=ok) as git:
            flutter.ensure_drive_checkout(cache, url, "pc", commit, {})
            self.assertEqual(git.call_count, 1)

    @unittest.skipUnless(shutil.which("bash"), "Bash is required")
    def test_bash_start_builds_and_packages(self):
        shutil.copyfile(Path(__file__).resolve().parents[1] / "start.sh", self.root / "start.sh")
        (self.root / "build.sh").write_text(
            'test -f out/.build.lock/pid || exit 42\nprintf "%s" "$*" > called\n')
        for options, variant in (([], "release"),
                                 (["debug"], "debug"), (["release"], "release")):
            subprocess.run([shutil.which("bash"), "start.sh", "flutter", *options],
                           cwd=self.root, check=True, timeout=20)
            self.assertEqual((self.root / "called").read_text(),
                             f"nomad_flutter build package --variant {variant} --env prod --sync-sdk")
            self.assertFalse((self.root / "out/.build.lock").exists())

    def test_reject_incompatible_actions(self):
        for options in (("publish",), ("package",), ("build", "package", "--num", "0"),
                        ("build", "package", "--keep", "-1"), ("--os", "win", "--arch", "arm64"),
                        ("--env", "staging"), ("--link", "dynamic"), ("--no-netdisk",)):
            with self.subTest(options=options), self.assertRaises(SystemExit):
                self.preview("--os", "mac", *options)


if __name__ == "__main__":
    unittest.main()
