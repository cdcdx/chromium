"""Desktop Photon sources and Windows Pub cache management."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import flutter_drive
import nomad_flutter as flutter

NOMAD_URL = "http://git.example/photon/photon-flutter.git"
PANDA_URL = "http://git.example/photon/panda-cloud-flutter.git"


class FlutterDriveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "nomad_flutter"

    def make_project(self, name, url, branch):
        project = self.root / name
        tools = project / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "drive_sdk.py").write_text(f"def source(): return {url!r}, {branch!r}\n")
        return project

    def test_each_browser_uses_its_own_sibling_and_manifest(self):
        env = dict(os.environ, XDG_CONFIG_HOME="original")
        for name, folder, url, branch in [
            ("nomad_flutter", "photon-flutter-nomad", NOMAD_URL, "feature/ember-brower-pc"),
            ("panda_flutter", "photon-flutter-panda", PANDA_URL, "embed-browser-pc"),
        ]:
            project = self.make_project(name, url, branch)
            repo = self.root / folder
            ssh = url.replace("http://git.example/", "git@git.example:")
            subprocess.run(["git", "init", "-q", repo], check=True)
            subprocess.run(["git", "-C", repo, "remote", "add", "origin", ssh], check=True)
            with flutter.drive_environment(project, env) as drive:
                self.assertEqual(drive.source(), (url, branch))
                actual = subprocess.check_output(["git", "ls-remote", "--get-url", url],
                                                 env=env, cwd=project, text=True)
                self.assertEqual(actual.strip(), ssh)
            self.assertEqual(env["XDG_CONFIG_HOME"], "original")

    def test_panda_accepts_the_branch_feat_sit_still_declares(self):
        # 网盘仓库切换还在独立分支上，feat/sit 暂时仍用 photon-flutter 的熊猫分支。
        project = self.make_project("panda_flutter", NOMAD_URL, "xm/embed-brower-pc")
        with flutter.drive_environment(project, {}) as drive:
            self.assertEqual(drive.source(), (NOMAD_URL, "xm/embed-brower-pc"))

    def test_borrows_the_sibling_that_actually_holds_the_repository(self):
        # 网盘仓库切换期间，同名同级目录可能放在另一产品下，按 origin 匹配复用。
        project = self.make_project("panda_flutter", NOMAD_URL, "xm/embed-brower-pc")
        repo = self.root / "photon-flutter-nomad"
        ssh = NOMAD_URL.replace("http://git.example/", "git@git.example:")
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(["git", "-C", repo, "remote", "add", "origin", ssh], check=True)
        env = dict(os.environ, XDG_CONFIG_HOME="original")
        with flutter.drive_environment(project, env):
            actual = subprocess.check_output(["git", "ls-remote", "--get-url", NOMAD_URL],
                                             env=env, cwd=project, text=True)
            self.assertEqual(actual.strip(), ssh)
        self.assertEqual(env["XDG_CONFIG_HOME"], "original")

    def test_reject_a_mismatched_repository_or_branch(self):
        for name, url, branch in [
            ("panda_flutter", NOMAD_URL, "embed-browser-pc"),
            ("panda_flutter", NOMAD_URL, "feature/ember-brower-pc"),
            ("nomad_flutter", NOMAD_URL, "embed-browser-pc"),
        ]:
            project = self.make_project(name, url, branch)
            with self.assertRaisesRegex(ValueError, name):
                with flutter.drive_environment(project, {}):
                    self.fail("wrong Photon source accepted")

    def test_shared_commit_still_has_distinct_pub_directories(self):
        commit = "a" * 40
        for url, name in [(NOMAD_URL, "photon-flutter"), (PANDA_URL, "panda-cloud-flutter")]:
            mirror, checkout = flutter_drive.pub_git_paths(self.root, url, commit)
            key = hashlib.sha1(url.encode()).hexdigest()
            self.assertEqual(mirror, self.root / "git/cache" / f"{name}-{key}")
            self.assertEqual(checkout, self.root / "git" / f"{name}-{commit}")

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
        mirror, checkout = flutter_drive.pub_git_paths(cache, NOMAD_URL, new)
        mirror.mkdir(parents=True)
        (checkout / ".git").mkdir(parents=True)
        env = {"PUB_CACHE": str(cache), "FLUTTER_ROOT": str(self.root), "NOMAD_PUB_OFFLINE": "1"}
        drive = SimpleNamespace(APP=app, PACKAGE="drive", source=lambda: (NOMAD_URL, "pc"),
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
        drive = SimpleNamespace(APP=app, PACKAGE="drive", source=lambda: (NOMAD_URL, "pc"),
                                _drive_packages=lambda data: {"drive": data.decode().split()[-1]})
        remote = subprocess.CompletedProcess([], 0, stdout=new + "\trefs/heads/pc\n")
        with patch.object(flutter.subprocess, "run", return_value=remote), \
                patch.object(flutter, "ensure_drive_checkout") as checkout, patch.object(flutter, "checked") as run:
            with flutter.cached_windows_drive(drive, env):
                checkout.assert_called_once_with(cache, NOMAD_URL, "pc", new, env)
                self.assertIn(new, lock.read_text())
                self.assertIn("get", run.call_args.args[0])
                self.assertEqual(env["NOMAD_PUB_OFFLINE"], "1")
            self.assertIn(old, lock.read_text())
            checkout.side_effect = ValueError("checkout failed")
            with self.assertRaisesRegex(ValueError, "checkout failed"):
                with flutter.cached_windows_drive(drive, env):
                    self.fail("should not enter pub upgrade")
            self.assertIn(old, lock.read_text())

    def test_failed_git_clone_does_not_leave_a_partial_checkout(self):
        cache = self.root / "empty cache"
        with patch.object(flutter.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaisesRegex(ValueError, "无法准备网盘"):
                flutter.ensure_drive_checkout(cache, NOMAD_URL, "pc", "1" * 40, {})
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["git", "clone"])
        self.assertIn("--mirror", command)
        self.assertNotIn("--branch", command)
        self.assertIn(NOMAD_URL, command)
        self.assertEqual(list((cache / "git").iterdir()), [])

    def test_cached_checkout_does_not_hide_a_stale_pub_mirror(self):
        cache = self.root / "pub"
        url, commit = NOMAD_URL, "1" * 40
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


if __name__ == "__main__":
    unittest.main()
