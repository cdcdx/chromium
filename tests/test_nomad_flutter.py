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

    def test_only_matching_delivery_is_accepted(self):
        flutter.check_delivery(self.sdk, self.project, "mac", self.version)
        with self.assertRaises(ValueError):
            flutter.check_delivery(self.sdk, self.project, "win", self.version)
        for key, bad in (("abi", "1.65"), ("deliveryId", self.version + "+101"),
                         ("archiveSha256", "0" * 64)):
            with self.subTest(key=key), patch.dict(self.lock, {key: bad}):
                self.write_lock()
                with self.assertRaises(ValueError):
                    flutter.check_delivery(self.sdk, self.project, "mac", self.version)

    def test_tamper_is_detected_even_when_zip_has_not_changed(self):
        (self.sdk / "kernel/.arupa-delivery-id").write_text("other")
        with self.assertRaisesRegex(RuntimeError, "SHA256 mismatch"):
            flutter.check_delivery(self.sdk, self.project, "mac", self.version)
        (self.sdk / "SHA256SUMS.txt").write_text("")
        with self.assertRaises(ValueError):
            flutter.check_delivery(self.sdk, self.project, "mac", self.version)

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

    @unittest.skipUnless(os.name == "nt", "Windows workspace lock")
    def test_windows_build_waits_for_other_entry_and_releases_on_error(self):
        child = """
import sys
from pathlib import Path
import nomad_flutter
with nomad_flutter.windows_build_lock(Path(sys.argv[1])):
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
                        with flutter.windows_build_lock(self.root):
                            wait.assert_called_once()
                            raise ValueError("failed build")
                    with flutter.windows_build_lock(self.root):
                        wait.assert_called_once()
            finally:
                other.stdin.close()

    def preview(self, *args):
        out = io.StringIO()
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "DRY_RUN", False), \
                patch.object(build.F, "chromium_version", return_value=self.version), \
                redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(build.main(["nomad_flutter", *args, "--dry-run"]), 0)
        return out.getvalue()

    def test_defaults_and_explicit_configuration(self):
        self.assertIn("mac/arm64 debug SIT", self.preview("--os", "mac"))
        self.assertIn("win/x64 release SIT", self.preview("build", "--os", "win"))
        self.assertIn("mac/arm64 release SIT", self.preview("--os", "mac", "--variant", "release"))
        self.assertIn("arupa-win-x64-1.2.3.4-static-102", self.preview("--os", "win"))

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
                patch.object(build.F, "chromium_version", return_value=self.version), \
                patch.object(flutter, "check_delivery"), patch.object(flutter, "build_windows", return_value=exe):
            for number in (1, 2):
                self.assertEqual(build.main(["nomad_flutter", "build", "package", "--dist-dir", str(dist)]), 0)
                final = dist / f"nomad-flutter-win-x64-1.2.3.4-release-{number}"
                self.assertEqual((final / exe.name).read_bytes(), b"exe")
                self.assertEqual((final / "data/app.so").read_bytes(), b"app")
                self.assertIn(file_sha256(exe), (final / "SHA256SUMS.txt").read_text())
                identity = json.loads((final / "build-manifest.json").read_text())["identity"]
                self.assertEqual(identity["project"], "nomad_flutter")
                self.assertEqual(identity["env"], "test")
        self.assertTrue(desktop.exists())
        self.assertEqual([p.name for p in release.iterdir() if p.is_file()], [exe.name])

    def test_mac_delivery_only_includes_the_current_app(self):
        app = self.project / "dist/ZhufengBrowser.app"
        app.mkdir(parents=True)
        (app / "binary").write_bytes(b"mac")
        (app.parent / "old.app").mkdir()
        dist = self.root / "custom"
        with patch.object(build, "ROOT", self.root), patch.object(build.F, "HOST_OS", "mac"), \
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
        for options, variant in (([], "debug" if sys.platform == "darwin" else "release"),
                                 (["debug"], "debug"), (["release"], "release")):
            subprocess.run([shutil.which("bash"), "start.sh", "flutter", *options],
                           cwd=self.root, check=True, timeout=20)
            self.assertEqual((self.root / "called").read_text(),
                             f"nomad_flutter build package --variant {variant}")
            self.assertFalse((self.root / "out/.build.lock").exists())

    def test_reject_incompatible_actions(self):
        for options in (("publish",), ("package",), ("build", "package", "--num", "0"),
                        ("build", "package", "--keep", "-1"), ("--os", "win", "--arch", "arm64"),
                        ("--env", "prod"), ("--link", "dynamic"), ("--no-netdisk",)):
            with self.subTest(options=options), self.assertRaises(SystemExit):
                self.preview("--os", "mac", *options)


if __name__ == "__main__":
    unittest.main()
