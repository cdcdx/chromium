"""Resolve each desktop browser's Photon checkout and Dart Pub cache."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import nomad


# Workspace names and remote repository names are different for both products.
DRIVE_SOURCES = {
    "nomad_flutter": ("photon-flutter-nomad", "photon/photon-flutter.git", "feature/ember-brower-pc"),
    "panda_flutter": ("photon-flutter-panda", "photon/panda-cloud-flutter.git", "embed-browser-pc"),
}


def _drive_module(project):
    # Importing drive_sdk by name would reuse the first project's APP and lock.
    tools = project / "tools"
    spec = importlib.util.spec_from_file_location(f"{project.name}_drive_sdk", tools / "drive_sdk.py")
    module = importlib.util.module_from_spec(spec)
    old_path = sys.path[:]
    sys.path.insert(0, str(tools))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = old_path
    return module


@contextmanager
def drive_environment(project, env):
    if not (project / "tools/drive_sdk.py").is_file():
        yield None
        return
    drive = _drive_module(project)
    url, branch = drive.source()
    folder, repository, expected_branch = DRIVE_SOURCES[project.name]
    parsed = urlsplit(url)
    if parsed.path != "/" + repository or branch != expected_branch:
        raise ValueError(f"{project.name} 的网盘来源应为 {repository} 分支 {expected_branch}")

    # Keep the canonical Pub URL. Only borrow the matching sibling's SSH transport.
    repo = project.parent / folder
    if parsed.scheme != "http" or not (repo / ".git").exists():
        yield drive
        return
    remote = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                            capture_output=True, text=True)
    ssh = f"git@{parsed.hostname}:{repository}"
    if remote.returncode or remote.stdout.strip() != ssh:
        yield drive
        return
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "git/config"
        config.parent.mkdir()
        subprocess.run(["git", "config", "--file", config, f"url.{ssh}.insteadOf", url], check=True)
        previous = env.get("XDG_CONFIG_HOME")
        env["XDG_CONFIG_HOME"] = directory
        try:
            yield drive
        finally:
            if previous is None:
                env.pop("XDG_CONFIG_HOME", None)
            else:
                env["XDG_CONFIG_HOME"] = previous


def pub_git_paths(cache, url, commit):
    # Match Pub's Git URL hash and repository basename, not the sibling directory.
    name = PurePosixPath(urlsplit(url).path).name.removesuffix(".git")
    if not re.fullmatch(r"[\w-]+", name) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("网盘仓库名或提交无效")
    git = cache / "git"
    key = hashlib.sha1(url.encode()).hexdigest()
    return git / "cache" / f"{name}-{key}", git / f"{name}-{commit}"


def _ensure_mirror(mirror, url, branch, commit, env):
    # Offline resolution still opens the bare mirror to read nested pubspecs.
    if not mirror.exists():
        with tempfile.TemporaryDirectory(dir=mirror.parent.parent, prefix=".mirror-") as work:
            stage = Path(work) / "mirror"
            # A mirror already copies all refs. Adding --branch can duplicate tag updates.
            command = ["git", "clone", "--mirror", "--", url, stage]
            if subprocess.run(command, env=env, capture_output=True).returncode:
                raise ValueError(f"无法准备网盘 {branch} 的 Git 镜像，请检查 Git 权限和网络")
            mirror.parent.mkdir(exist_ok=True)
            stage.rename(mirror)

    def in_mirror(*args):
        return subprocess.run(["git", "--git-dir", mirror, *args],
                              capture_output=True, env=env).returncode == 0

    probe = ("cat-file", "-e", commit + "^{commit}")
    if not in_mirror(*probe):
        print(f"[INFO] 更新网盘 Git 镜像 {branch} @ {commit[:12]}", flush=True)
        ref = "refs/heads/" + branch
        if not in_mirror("fetch", "--no-tags", "--", url, f"{ref}:{ref}") or not in_mirror(*probe):
            raise ValueError(f"网盘 Git 镜像缺少提交 {commit[:12]}，请检查分支、网络和 Git 权限")


def ensure_drive_checkout(cache, url, branch, commit, env):
    """Materialize Pub's revision directory before it reads nested pubspecs."""
    mirror, checkout = pub_git_paths(cache, url, commit)
    git = checkout.parent
    git.mkdir(parents=True, exist_ok=True)
    _ensure_mirror(mirror, url, branch, commit, env)
    if (checkout / ".git").is_dir():
        return
    if checkout.exists():
        raise ValueError(f"网盘缓存目录不完整，已保留现场: {checkout}")
    print(f"[INFO] 准备网盘提交 {commit[:12]}（本地 Git 镜像）", flush=True)
    with tempfile.TemporaryDirectory(dir=git, prefix=".drive-") as work:
        stage = Path(work) / "checkout"
        commands = [
            ["clone", "--no-checkout", "-c", "core.longpaths=true", "--", mirror, stage],
            ["-C", stage, "checkout", "--detach", commit],
            ["-C", stage, "diff", "--quiet", "HEAD", "--"],
        ]
        for command in commands:
            if subprocess.run(["git", *command], env=env, capture_output=True).returncode:
                raise ValueError(f"无法准备网盘 {branch} @ {commit[:12]}，请检查 Git 权限、网络和磁盘空间")
        head = subprocess.check_output(["git", "-C", stage, "rev-parse", "HEAD"], env=env, text=True)
        if head.strip() != commit:
            raise ValueError("网盘检出版本与远端提交不符")
        (stage / ".git/pub-packages").write_text(".", encoding="utf-8")
        stage.rename(checkout)
        nomad.inherit_published_permissions(checkout)
