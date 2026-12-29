"""Build the desktop Flutter browser against a verified local Arupa delivery."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import urlsplit

import fetch
import nomad
import source_provenance as provenance
from apple_tools import prepare_mac_toolchain
from nomad_flutter_sdk import check_delivery, latest_sdk, read_json, replace_lock, select_sdk_lock, sync_sdk

BUILDER_ARCHES = {"mac": ("arm64",), "win": ("x64",), "linux": ("x64", "arm64")}


def checked(command, cwd, env, *, retry_plugin_links=False):
    print("[INFO]", " ".join(map(str, command)), flush=True)
    if retry_plugin_links:
        # Flutter writes its plugin metadata before attempting symlinks. Only
        # retry this specific failure, once, after fixing the missing links.
        with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            link_error = b""
            for line in process.stdout:
                if b"Building with plugins requires symlink support" in line:
                    link_error = line + process.stdout.read()
                    break
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            if process.wait() == 0:
                return
            if not link_error or not create_plugin_junctions(cwd, pub_cache(env)):
                sys.stdout.buffer.write(link_error)
                sys.stdout.buffer.flush()
                raise subprocess.CalledProcessError(process.returncode, command)
        print("[INFO] 已创建 Windows 插件目录联接，重新执行 Flutter 构建", flush=True)
    subprocess.run(list(map(str, command)), cwd=cwd, env=env, check=True)


def paths(env, *folders):
    env["PATH"] = os.pathsep.join([*(str(p) for p in folders if p.is_dir()), env["PATH"]])


@contextmanager
def build_lock(root, name):
    # Direct builds share the same Flutter runner and packaging input across environments.
    lock = root / "out" / (f"{name}.windows.lock" if os.name == "nt" else f"{name}.lock")
    lock.parent.mkdir(exist_ok=True)
    with lock.open("a+b") as stream:
        if os.name != "nt":
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield
            return
        import msvcrt
        stream.seek(0)
        waiting = False
        while True:
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno != errno.EACCES:
                    raise
                if not waiting:
                    print("[INFO] 正在等待当前工作区的 Windows Flutter 构建完成", flush=True)
                    waiting = True
                time.sleep(2)
        yield


@contextmanager
def drive_environment(project, env):
    # Use the sibling checkout's SSH transport only for the same server and
    # repository. Do not change Git settings for other commands or users.
    if not (project / "tools/drive_sdk.py").is_file():
        yield
        return
    old_path = sys.path[:]
    sys.path.insert(0, str(project / "tools"))
    try:
        import drive_sdk
        url, _ = drive_sdk.source()
    finally:
        sys.path[:] = old_path
    repo = project.parent / "photon-flutter"
    if not (repo / ".git").exists():
        yield drive_sdk
        return
    remote = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                            capture_output=True, text=True)
    parsed = urlsplit(url)
    ssh = f"git@{parsed.hostname}:{parsed.path.lstrip('/')}"
    if remote.returncode or remote.stdout.strip() != ssh or parsed.scheme != "http":
        yield drive_sdk
        return
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "git/config"
        config.parent.mkdir()
        subprocess.run(["git", "config", "--file", config, f"url.{ssh}.insteadOf", url], check=True)
        env["XDG_CONFIG_HOME"] = folder
        yield drive_sdk


def pub_cache(env):
    return Path(env.get("PUB_CACHE") or Path(env["LOCALAPPDATA"]) / "Pub/Cache")


def create_plugin_junctions(project, cache):
    import _winapi

    app = project / "apps/browser"
    plugins = read_json(app / ".flutter-plugins-dependencies")["plugins"]["windows"]
    links = app / "windows/flutter/ephemeral/.plugin_symlinks"
    if links.resolve() != app.resolve() / "windows/flutter/ephemeral/.plugin_symlinks":
        raise ValueError("Windows 插件目录指向项目外部")
    links.mkdir(parents=True, exist_ok=True)
    created = False
    for plugin in plugins:
        name = plugin["name"]
        target = Path(plugin["path"]).resolve(strict=True)
        if (not re.fullmatch(r"[A-Za-z0-9_]+", name) or not (target / "pubspec.yaml").is_file()
                or not any(target.is_relative_to(root.resolve()) for root in (project, cache))):
            raise ValueError(f"Windows 插件名或目录无效: {name}")
        link = links / name
        if not os.path.lexists(link):
            _winapi.CreateJunction(str(target), str(link))
            created = True
        if not link.samefile(target):
            raise ValueError(f"Windows 插件目录与当前依赖不一致: {name}")
    return created


def ensure_drive_checkout(cache, url, branch, commit, env):
    """Materialize Pub's revision directory before it reads nested pubspecs."""
    git = cache / "git"
    # Pub also reads the bare mirror when a revision checkout already exists.
    # Refresh only this branch and verify the requested object before Pub runs.
    mirror = git / "cache" / ("photon-flutter-" + hashlib.sha1(url.encode()).hexdigest())
    local = mirror.is_dir()
    if local:
        def in_mirror(*args):
            return subprocess.run(["git", "--git-dir", mirror, *args],
                                  capture_output=True, env=env).returncode == 0

        probe = ("cat-file", "-e", commit + "^{commit}")
        if not in_mirror(*probe):
            print(f"[INFO] 更新网盘 Git 镜像 {branch} @ {commit[:12]}", flush=True)
            ref = "refs/heads/" + branch
            if not in_mirror("fetch", "--no-tags", "--", url, f"{ref}:{ref}") or not in_mirror(*probe):
                raise ValueError(f"网盘 Git 镜像缺少提交 {commit[:12]}，请检查分支、网络和 Git 权限")
    checkout = git / f"photon-flutter-{commit}"
    if (checkout / ".git").is_dir():
        return
    if checkout.exists():
        raise ValueError(f"网盘缓存目录不完整，已保留现场: {checkout}")
    print(f"[INFO] 准备网盘提交 {commit[:12]}（{'本地 Git 镜像' if local else '远端分支'}）", flush=True)
    git.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=git, prefix=".drive-") as work:
        stage = Path(work) / "checkout"
        source = mirror if local else url
        options = [] if local else ["--single-branch", "--branch", branch, "--depth=1"]
        commands = [
            ["clone", "--no-checkout", "-c", "core.longpaths=true", *options, "--", source, stage],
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
        # A partial checkout must never be visible to another Pub process.
        stage.rename(checkout)
        nomad.inherit_published_permissions(checkout)


@contextmanager
def cached_windows_drive(drive, env):
    # On Windows Pub can decode git show as the local code page during
    # upgrade. Resolve from verified UTF-8 files, even on a new revision.
    if drive is None:
        yield
        return
    lock = drive.APP / "pubspec.lock"
    original = lock.read_bytes()
    packages = drive._drive_packages(original)
    current = packages.get(drive.PACKAGE)
    url, branch = drive.source()
    ref = "refs/heads/" + branch
    result = subprocess.run(["git", "ls-remote", "--refs", "--", url, ref],
                            capture_output=True, text=True, env=env, timeout=60)
    head = result.stdout.split()
    if result.returncode or len(head) != 2 or head[1] != ref or not re.fullmatch("[0-9a-f]{40}", head[0]):
        raise ValueError(f"无法确认网盘 {branch} 的远端提交，请检查 Git 权限和网络")
    if not re.fullmatch("[0-9a-f]{40}", current or "") or set(packages.values()) != {current}:
        raise ValueError("pubspec.lock 中的网盘提交缺失或不一致")
    commit = head[0]
    cache = pub_cache(env)
    ensure_drive_checkout(cache, url, branch, commit, env)
    if current == commit:
        if (cache / "hosted").is_dir():
            env.setdefault("NOMAD_PUB_OFFLINE", "1")
        yield
        return
    # A sibling of apps/browser preserves the relative path dependencies.
    with tempfile.TemporaryDirectory(dir=drive.APP.parent, prefix="flutter-pub-") as folder:
        scratch = Path(folder)
        shutil.copyfile(drive.APP / "pubspec.yaml", scratch / "pubspec.yaml")
        draft = scratch / "pubspec.lock"
        # Only refresh Git refs belonging to this repository.
        sections = re.split(rb"(?m)(?=^  \w+:\r?$)", original)
        for i, section in enumerate(sections):
            name = section.split(b":", 1)[0].strip().decode("utf-8")
            if name in packages:
                sections[i] = section.replace(current.encode(), commit.encode())
        draft.write_bytes(b"".join(sections))
        dart = Path(env["FLUTTER_ROOT"]) / "bin/cache/dart-sdk/bin/dart.exe"
        try:
            checked([dart, "pub", "get", "--offline"], scratch, env)
        except subprocess.CalledProcessError:
            if env.get("NOMAD_PUB_OFFLINE") == "1":
                raise
            print("[INFO] 尝试联网解析网盘依赖", flush=True)
            checked([dart, "pub", "get"], scratch, env)
        resolved = draft.read_bytes()
    resolved_packages = drive._drive_packages(resolved)
    if resolved_packages.get(drive.PACKAGE) != commit or set(resolved_packages.values()) != {commit}:
        raise ValueError("网盘缓存与远端提交不一致")
    env.setdefault("NOMAD_PUB_OFFLINE", "1")
    replace_lock(lock, original, resolved)
    try:
        # drive_sdk still checks the remote, package graph and Git checkout.
        yield
    finally:
        # A concurrent checkout may have restored these exact bytes already.
        # Never overwrite a third version of the lockfile.
        if lock.read_bytes() != original:
            replace_lock(lock, resolved, original)


def apple_environment(project, env):
    prepare_mac_toolchain(fetch.load_config())
    env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    env.pop("SDKROOT", None)
    env["SDKROOT"] = subprocess.check_output(
        ["xcrun", "--sdk", "macosx", "--show-sdk-path"], env=env, text=True).strip()
    paths(env, project / ".tooling/build-venv/bin")
    if not shutil.which("pod", path=env["PATH"]) and shutil.which("ruby", path=env["PATH"]):
        gems = subprocess.check_output(["ruby", "-e", "puts Gem.bindir"], text=True, env=env)
        paths(env, Path(gems.strip()))


@contextmanager
def mac_sources(project):
    # A local drive override is for development only. Keep it in place while
    # giving the build resolver an independent source tree and lockfile.
    if not (project / "apps/browser/pubspec_overrides.yaml").exists():
        yield project
        return
    folder = project.parent / ".build"
    folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nomad-flutter-", dir=folder) as scratch:
        stage = Path(scratch)
        files = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=project)
        for name in files.split(b"\0"):
            if not name:
                continue
            path = Path(os.fsdecode(name))
            if not (project / path).exists():
                continue
            (stage / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / path, stage / path, follow_symlinks=False)
        cache = project / ".tooling/downloads"
        if cache.is_dir():
            (stage / ".tooling").mkdir(exist_ok=True)
            (stage / ".tooling/downloads").symlink_to(cache, target_is_directory=True)
        yield stage


def app_name(project):
    """产品名跟随工程配置：macOS 取 AppInfo.xcconfig，Windows 取顶层 CMake 的 BINARY_NAME。"""
    macos = project / "apps/browser/macos/Runner/Configs/AppInfo.xcconfig"
    if macos.is_file():
        for line in macos.read_text("utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key.strip() == "PRODUCT_NAME" and value.strip():
                return value.strip()
    cmake = project / "apps/browser/windows/CMakeLists.txt"
    if cmake.is_file():
        found = re.search(r'(?m)^set\(BINARY_NAME\s+"?([^")\s]+)"?\)', cmake.read_text("utf-8"))
        if found:
            return found.group(1)
    raise ValueError(f"无法确认 {project.name} 的浏览器产品名")


def flutter_root(root, project):
    """Flutter SDK 优先进本仓 .tooling；未初始化时复用工作区里版本一致的 SDK。"""
    local = project / ".tooling/flutter-sdk"
    if (local / "bin/flutter").is_file():
        return local
    wanted = read_json(project / "tools/sdk-lock.json").get("flutterVersion")
    for candidate in sorted(root.glob("*/.tooling/flutter-sdk")):
        metadata = candidate / "bin/cache/flutter.version.json"
        if not ((candidate / "bin/flutter").is_file() and metadata.is_file()):
            continue
        if read_json(metadata).get("frameworkVersion") == wanted:
            return candidate
    raise ValueError(f"缺少 Flutter {wanted} SDK：请先在 {project.name} 运行 tools/bootstrap.py")


def declared_assets(lock):
    """列出锁文件声明的第三方归档：带 cacheName 的条目才是构建脚本会缓存的压缩包。"""
    found = []

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("sha256"), str) and node.get("cacheName"):
                found.append((node["cacheName"], node["sha256"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(read_json(lock))
    return found


def seed_assets(root, project):
    """缓存缺失的归档从工作区其他工程复用，避免重复下载以及上游归档重新生成导致摘要不符。"""
    for lock in sorted((project / "tools").glob("*-lock.json")):
        for name, wanted in declared_assets(lock):
            target = project / ".tooling/downloads" / name
            if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == wanted:
                continue
            for candidate in sorted(root.glob(f"*/.tooling/downloads/{name}")):
                if candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == wanted:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(candidate, target)
                    break


def whisper_macos_archive(root, project):
    """Whisper 源码归档随仓库缓存；本仓未下载时复用工作区里摘要一致的副本。"""
    lock = read_json(project / "tools/whisper-runtime-lock.json")
    wanted = lock["macosArm64"]["sha256"]
    candidates = [project / f".tooling/downloads/whisper-{lock['version']}.tar.gz"]
    candidates += sorted(root.glob(f"*/.tooling/downloads/whisper-{lock['version']}.tar.gz"))
    for candidate in candidates:
        if candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == wanted:
            return candidate
    return None


def build_mac(root, project, env, variant):
    apple_environment(project, env)
    seed_assets(root, project)
    archive = whisper_macos_archive(root, project)
    if archive:
        env.setdefault("WHISPER_MACOS_SOURCE_ARCHIVE", str(archive))
    name = app_name(project)
    with mac_sources(project) as source:
        checked(["bash", "tools/build-browser.sh", variant], source, env)
        if source != project:
            checked([sys.executable, "tools/rotate_macos_app.py",
                     source / f"dist/{name}.app", project / "dist"], project, env)
            symbols = source / "dist/symbols"
            if symbols.exists():
                shutil.copytree(symbols, project / "dist/symbols", dirs_exist_ok=True)
    return project / f"dist/{name}.app"


def build_windows(project, sdk, env, variant):
    paths(env, project / ".tooling/bin")
    if not shutil.which("nuget", path=env["PATH"]):
        raise ValueError(f"请将 NuGet CLI 加入 PATH 或放到 {project.name}/.tooling/bin")
    # Flutter 的 jni 插件在配置桌面目标时也需要 JVM 头文件和导入库。
    jdk = project / ".tooling/jdk"
    if (jdk / "include/jni.h").is_file() and (jdk / "lib/jvm.lib").is_file():
        env.setdefault("JAVA_HOME", str(jdk))
    if env.get("JAVA_HOME"):
        paths(env, Path(env["JAVA_HOME"]) / "bin")
    env["CL"] = (env.get("CL", "") + " /utf-8").strip()
    runtime = project / ".runtime"
    with nomad.inherit_replaced_permissions(runtime / "windows-x64/arupa"):
        checked([sys.executable, "tools/build-windows-runtime.py", "--sdk", sdk], project, env)
    if not (runtime / "windows-x64/whisper/whisper-cli.exe").exists():
        checked([sys.executable, "tools/stage-whisper-runtime.py"], project, env)
    if not (runtime / "voice-runtime/windows-x64/kokoro_voice.exe").exists():
        checked([sys.executable, "tools/stage-kokoro-runtime.py", "--platform", "windows-x64"], project, env)
    app = project / "apps/browser"
    result = app / "build/windows/x64/runner" / variant.title()
    with nomad.inherit_replaced_permissions(app / ".dart_tool/package_config.json", result.with_suffix(".drive.json")):
        checked([sys.executable, "tools/drive_sdk.py", "build", "windows", "--mode", variant],
                project, env, retry_plugin_links=True)
    for name in ("arupa_kernel.dll", "arupa_render.exe", "arupa_kernel_host.exe", ".arupa-delivery-id"):
        dest = result / "arupa"
        if name != "arupa_kernel_host.exe":
            dest /= "arupa-desktop"
        if provenance.file_sha256(dest / name) != provenance.file_sha256(sdk / "kernel" / name):
            raise ValueError(f"Windows 产物中的内核组件不匹配: {name}")
    return result / f"{app_name(project)}.exe"


def package(root, args, product, identity, delivery):
    # Keep the runner build directory untouched and exclude older macOS apps.
    output = root / "out"
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=identity["project"].replace("_", "-") + "-", dir=output) as work:
        payload = Path(work) / "payload"
        if identity["os"] == "mac":
            payload.mkdir()
            nomad.copy_payload_tree(product, payload / product.name, "mac")
        else:
            nomad.copy_payload_tree(product.parent, payload, identity["os"])
        nomad.seal(payload, identity, {"kernelDeliveryId": delivery})
        return nomad.package(args, payload, identity) / product.name


def build_environment(project, backend):
    env = os.environ.copy()
    configured = env.pop("NOMAD_IE_PROD_KEYS", None)
    if backend == "prod":
        keys = Path(configured).expanduser() if configured else project / "secrets/ie-dns-client.json"
        if not keys.is_file():
            raise ValueError("生产构建需要有效的 NOMAD_IE_PROD_KEYS 文件路径，"
                             f"或在 {project.name}/secrets/ie-dns-client.json 放置生产配置")
        # The child may compile in a temporary checkout with a different working directory.
        env["NOMAD_IE_PROD_KEYS"] = str(keys.resolve())
    return env


def run(root, args, parser, host_cpu):
    target = args.os or fetch.HOST_OS
    name = args.project
    supported = BUILDER_ARCHES.get(target, ())
    if not supported:
        parser.error(f"{name} 不支持目标系统 {target}")
    arch = args.arch or (host_cpu if target == fetch.HOST_OS else supported[0])
    if arch not in supported:
        parser.error(f"{name} 构建器不支持 {target}/{arch}，{target} 支持 {', '.join(supported)}")
    if args.actions not in ([], ["build"], ["build", "package"]) or args.dmg or args.zip or args.link != "static":
        parser.error(f"{name} 仅支持静态 SDK 的 build 或 build package 动作")
    if (args.num is not None and args.num < 1) or args.keep < 0:
        parser.error("--num 必须大于 0，--keep 不能为负数")
    if args.no_netdisk:
        parser.error(f"{name} 构建必须包含网盘")
    backend = args.env or "test"
    project = root / name
    version = fetch.chromium_version()
    if args.ver and args.ver != version:
        parser.error("指定版本与 Chromium 版本不一致")
    if not args.dry_run and (target, arch) != (fetch.HOST_OS, host_cpu):
        parser.error(f"{name} {target}/{arch} 需要对应系统和架构的宿主，当前为 {fetch.HOST_OS}/{host_cpu}")
    identity = {"project": name, "os": target, "arch": arch,
                "version": version, "variant": args.variant, "env": backend}
    try:
        with nullcontext() if args.dry_run else build_lock(root, name):
            if args.sync_sdk:
                sdk, delivery = latest_sdk(args.dist_dir, target, arch, version)
            else:
                lock = select_sdk_lock(project, target, arch, version)
                delivery = lock["deliveryId"]
                sdk = (args.delivery or args.dist_dir / Path(lock["archive"]["name"]).stem).resolve()
            label = "PROD" if backend == "prod" else "SIT"
            print(f"[INFO] {name} {target}/{arch} {args.variant} {label} SDK {sdk}", flush=True)
            if args.dry_run:
                if args.sync_sdk:
                    print(f"[INFO] 将校验并同步 {target}-{arch} SDK 锁至 {delivery}")
                if "package" in args.actions:
                    print(f"[INFO] {args.dist_dir / nomad.delivery_base(identity)}-{args.num or '<n>'}")
                return 0
            env = build_environment(project, backend)
            if args.sync_sdk:
                sync_sdk(project, sdk, target, arch, version, delivery)
            else:
                check_delivery(sdk, lock, target, arch, version)
            product = _build(root, args, identity, sdk, delivery, env)
    except subprocess.CalledProcessError as exc:
        return exc.returncode or 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    print(f"[INFO] {product}")
    return 0


def _build(root, args, identity, sdk, delivery, env):
    project = root / identity["project"]
    target, arch = identity["os"], identity["arch"]
    env.update(ARUPA_SDK_ROOT=str(sdk), ARUPA_TARGET_ARCH=arch, PYTHONUTF8="1")
    env.setdefault("FLUTTER_ROOT", str(flutter_root(root, project)))
    paths(env, Path(env["FLUTTER_ROOT"]) / "bin")
    with drive_environment(project, env) as drive:
        if target == "mac":
            product = build_mac(root, project, env, args.variant)
        elif target == "linux":
            paths(env, project / ".tooling/bin", root / "src/third_party/ninja",
                  root / "src/third_party/llvm-build/Release+Asserts/bin")
            checked([sys.executable, "tools/drive_sdk.py", "build", "linux",
                     "--mode", args.variant], project, env)
            result = project / "apps/browser/build/linux" / arch / args.variant / "bundle"
            product, kernel = result / "browser", result / "data/arupa/kernel"
            executable = result / app_name(project)
            if not product.exists() and executable.is_file():
                product, kernel = executable, result / "arupa"
            for name in ("libarupa_kernel.so", "arupa_render", ".arupa-delivery-id"):
                if provenance.file_sha256(kernel / name) != provenance.file_sha256(sdk / "kernel" / name):
                    raise ValueError(f"Linux 产物中的内核组件不匹配: {name}")
        else:
            with cached_windows_drive(drive, env):
                product = build_windows(project, sdk, env, args.variant)
        if not product.exists():
            raise ValueError(f"缺少浏览器产物 {product}")
        if "package" in args.actions:
            product = package(root, args, product, identity, delivery)
    return product
