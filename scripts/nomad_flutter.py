"""Build the desktop Flutter browser against a verified local Arupa delivery."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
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

BUILDER_ARCHES = {"mac": ("arm64",), "win": ("x64",), "linux": ("x64", "arm64")}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def select_sdk_lock(project, target, arch, version):
    document = read_json(project / "tools/sdk-lock.json")
    key = f"{target}-{arch}"
    if "targets" in document:
        reader = runpy.run_path(str(project / "tools/sdk_target.py"))
        record = reader["sdk_target_from_lock"](document, target, arch)
    else:
        # Older product checkouts kept the Mac lock at the top level and
        # placed the Windows ZIP identity in the packaging toolchain lock.
        old_keys = {"win-x64": "windowsX64", "linux-x64": "linuxX64"}
        record = document if key == "mac-arm64" else document.get(old_keys.get(key))
        if not record:
            raise ValueError(f"SDK 锁缺少目标 {key}")
        archive = (read_json(project / "tools/windows-package/tooling-lock.json")["sdkArchive"]
                   if key == "win-x64" else {"sha256": record["archiveSha256"]})
        name = f"arupa-{key}-{record['deliveryId'].replace('+', '-static-')}.zip"
        if archive.get("name", name) != name:
            raise ValueError(f"SDK 锁 {key} 的归档名与交付号不同，要求 {name}")
        record = {**record, "archive": {**archive, "name": name}}
    if not record["deliveryId"].startswith(version + "+"):
        raise ValueError(f"Chromium {version} 与锁定内核 {record['deliveryId']} 版本不同")
    return record


def check_delivery(sdk, lock, target, arch, version):
    delivery = lock["deliveryId"]
    info = lock["archive"]
    bundle = Path(str(sdk) + ".zip")
    key = f"{target}-{arch}"
    if bundle.name != info["name"]:
        raise ValueError(f"{key} SDK ZIP 文件名与锁定版本不同：应为 {info['name']}，实际 {bundle.name}")
    size = bundle.stat().st_size
    if "size" in info and size != info["size"]:
        raise ValueError(f"{key} SDK ZIP 大小与锁定版本不同：{bundle.name}，"
                         f"期望 {info['size']} 字节，实际 {size} 字节")
    actual = provenance.file_sha256(bundle)
    if actual != info["sha256"]:
        raise ValueError(f"{key} SDK ZIP SHA-256 与锁定版本不同：{bundle.name}，"
                         f"期望 {info['sha256']}，实际 {actual}")
    with zipfile.ZipFile(bundle) as archive:
        manifest = archive.read(sdk.name + "/SHA256SUMS.txt")
        if manifest != (sdk / "SHA256SUMS.txt").read_bytes():
            raise ValueError("SDK 解压清单与锁定 ZIP 不一致")
    record = provenance.kernel_delivery_provenance(sdk)
    marker = (sdk / "kernel/.arupa-delivery-id").read_text(encoding="utf-8").strip()
    identity = read_json(sdk / "source-provenance.json")["identity"]
    expected = {"project": "arupa_desktop", "version": version, "os": target,
                "arch": arch, "link": "static"}
    if marker != delivery or record["source"]["abi"] != lock["abi"] or identity != expected:
        raise ValueError(f"SDK 平台、交付号或 ABI 不匹配，要求 {target} {delivery} ABI {lock['abi']}")
    print(f"[INFO] {target} Arupa {marker} ABI {lock['abi']} 校验通过", flush=True)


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
def windows_build_lock(root):
    # Direct build.sh / build.py calls skip the start scripts' lock. Both
    # Windows builds temporarily replace the same Dart package_config.json.
    if os.name != "nt":
        yield
        return
    import msvcrt

    lock = root / "out/nomad_flutter.windows.lock"
    lock.parent.mkdir(exist_ok=True)
    # Closing the handle releases the byte lock even on build failure or exit.
    with lock.open("a+b") as stream:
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


def replace_lock(path, expected, content):
    # A sibling file inherits the workspace ACL, unlike a private temp folder.
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        if path.read_bytes() != expected:
            raise ValueError("另一进程修改了 pubspec.lock，已保留现场")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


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


def build_mac(project, env, variant):
    apple_environment(project, env)
    version = read_json(project / "tools/whisper-runtime-lock.json")["version"]
    archive = project / f".tooling/downloads/whisper-{version}.tar.gz"
    if archive.is_file():
        env.setdefault("WHISPER_MACOS_SOURCE_ARCHIVE", str(archive))
    with mac_sources(project) as source:
        checked(["bash", "tools/build-browser.sh", variant], source, env)
        if source != project:
            checked([sys.executable, "tools/rotate_macos_app.py",
                     source / "dist/ZhufengBrowser.app", project / "dist"], project, env)
            symbols = source / "dist/symbols"
            if symbols.exists():
                shutil.copytree(symbols, project / "dist/symbols", dirs_exist_ok=True)
    return project / "dist/ZhufengBrowser.app"


def build_windows(project, sdk, env, variant):
    paths(env, project / ".tooling/bin")
    if not shutil.which("nuget", path=env["PATH"]):
        raise ValueError("请将 NuGet CLI 加入 PATH 或放到 nomad_flutter/.tooling/bin")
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
    return result / "ZhufengBrowser.exe"


def package(root, args, product, identity, delivery):
    # Keep the runner build directory untouched and exclude older macOS apps.
    output = root / "out"
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nomad-flutter-", dir=output) as work:
        payload = Path(work) / "payload"
        if identity["os"] == "mac":
            payload.mkdir()
            nomad.copy_payload_tree(product, payload / product.name, "mac")
        else:
            nomad.copy_payload_tree(product.parent, payload, identity["os"])
        nomad.seal(payload, identity, {"kernelDeliveryId": delivery})
        return nomad.package(args, payload, identity) / product.name


def run(root, args, parser, host_cpu):
    target = args.os or fetch.HOST_OS
    supported = BUILDER_ARCHES.get(target, ())
    if not supported:
        parser.error(f"nomad_flutter 不支持目标系统 {target}")
    arch = args.arch or (host_cpu if target == fetch.HOST_OS else supported[0])
    if arch not in supported:
        parser.error(f"nomad_flutter 构建器不支持 {target}/{arch}，{target} 支持 {', '.join(supported)}")
    if args.actions not in ([], ["build"], ["build", "package"]) or args.dmg or args.zip or args.link != "static":
        parser.error("nomad_flutter 仅支持静态 SDK 的 build 或 build package 动作")
    if (args.num is not None and args.num < 1) or args.keep < 0:
        parser.error("--num 必须大于 0，--keep 不能为负数")
    if args.env not in (None, "test") or args.no_netdisk:
        parser.error("nomad_flutter 使用默认 SIT 环境并包含网盘")
    project = root / "nomad_flutter"
    version = fetch.chromium_version()
    if args.ver and args.ver != version:
        parser.error("指定版本与 Chromium 版本不一致")
    try:
        lock = select_sdk_lock(project, target, arch, version)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(f"读取 {target}/{arch} SDK 锁失败: {exc}")
    delivery = lock["deliveryId"]
    name = Path(lock["archive"]["name"]).stem
    sdk = (args.delivery or args.dist_dir / name).resolve()
    identity = {"project": "nomad_flutter", "os": target, "arch": arch,
                "version": version, "variant": args.variant, "env": "test"}
    print(f"[INFO] nomad_flutter {target}/{arch} {args.variant} SIT SDK {sdk}", flush=True)
    if args.dry_run:
        if "package" in args.actions:
            print(f"[INFO] {args.dist_dir / nomad.delivery_base(identity)}-{args.num or '<n>'}")
        return 0
    if (target, arch) != (fetch.HOST_OS, host_cpu):
        parser.error(f"nomad_flutter {target}/{arch} 需要对应系统和架构的宿主，当前为 {fetch.HOST_OS}/{host_cpu}")
    env = dict(os.environ, ARUPA_SDK_ROOT=str(sdk), ARUPA_TARGET_ARCH=arch, PYTHONUTF8="1")
    env.setdefault("FLUTTER_ROOT", str(project / ".tooling/flutter-sdk"))
    paths(env, Path(env["FLUTTER_ROOT"]) / "bin")
    try:
        check_delivery(sdk, lock, target, arch, version)
        with windows_build_lock(root), drive_environment(project, env) as drive:
            if target == "mac":
                product = build_mac(project, env, args.variant)
            elif target == "linux":
                paths(env, project / ".tooling/bin", root / "src/third_party/ninja",
                      root / "src/third_party/llvm-build/Release+Asserts/bin")
                checked([sys.executable, "tools/drive_sdk.py", "build", "linux",
                         "--mode", args.variant], project, env)
                result = project / "apps/browser/build/linux" / arch / args.variant / "bundle"
                product, kernel = result / "browser", result / "data/arupa/kernel"
                if not product.exists() and (result / "ZhufengBrowser").is_file():
                    product, kernel = result / "ZhufengBrowser", result / "arupa"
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
    except subprocess.CalledProcessError as exc:
        return exc.returncode or 1
    except (OSError, RuntimeError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    print(f"[INFO] {product}")
    return 0
