"""Build the desktop Flutter browser against a verified local Arupa delivery."""
from __future__ import annotations

from contextlib import contextmanager
import errno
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

CPUS = {"mac": "arm64", "win": "x64"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check_delivery(sdk, project, target, version):
    lock = read_json(project / "tools/sdk-lock.json")
    if target == "win":
        lock = lock["windowsX64"]
        archive = read_json(project / "tools/windows-package/tooling-lock.json")["sdkArchive"]
        digest = archive["sha256"]
    else:
        digest = lock["archiveSha256"]
    delivery = lock["deliveryId"]
    if not delivery.startswith(version + "+"):
        raise ValueError(f"Chromium {version} 与锁定内核 {delivery} 版本不同")
    bundle = Path(str(sdk) + ".zip")
    if provenance.file_sha256(bundle) != digest:
        raise ValueError("SDK ZIP SHA-256 与锁定版本不同")
    with zipfile.ZipFile(bundle) as archive:
        manifest = archive.read(sdk.name + "/SHA256SUMS.txt")
        if manifest != (sdk / "SHA256SUMS.txt").read_bytes():
            raise ValueError("SDK 解压清单与锁定 ZIP 不一致")
    record = provenance.kernel_delivery_provenance(sdk)
    marker = (sdk / "kernel/.arupa-delivery-id").read_text(encoding="utf-8").strip()
    identity = read_json(sdk / "source-provenance.json")["identity"]
    expected = {"project": "arupa_desktop", "version": version, "os": target,
                "arch": CPUS[target], "link": "static"}
    if marker != delivery or record["source"]["abi"] != lock["abi"] or identity != expected:
        raise ValueError(f"SDK 平台、交付号或 ABI 不匹配，要求 {target} {delivery} ABI {lock['abi']}")
    print(f"[INFO] {target} Arupa {marker} ABI {lock['abi']} 校验通过", flush=True)


def checked(command, cwd, env):
    print("[INFO]", " ".join(map(str, command)), flush=True)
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
    repo = project.parent / "photon-flutter"
    if not (repo / ".git").exists():
        yield
        return
    remote = subprocess.run(["git", "-C", repo, "remote", "get-url", "origin"],
                            capture_output=True, text=True)
    if remote.returncode:
        yield
        return
    origin = remote.stdout.strip()
    old_path = sys.path[:]
    sys.path.insert(0, str(project / "tools"))
    try:
        import drive_sdk
        url, _ = drive_sdk.source()
        if os.name == "nt":
            packages = drive_sdk._drive_packages((drive_sdk.APP / "pubspec.lock").read_bytes())
            commit = packages.get(drive_sdk.PACKAGE)
            cache = Path(env.get("PUB_CACHE") or Path(env["LOCALAPPDATA"]) / "Pub/Cache")
            if commit and (cache / "git" / f"photon-flutter-{commit}" / ".git").is_dir():
                env.setdefault("NOMAD_PUB_OFFLINE", "1")
    finally:
        sys.path[:] = old_path
    parsed = urlsplit(url)
    ssh = f"git@{parsed.hostname}:{parsed.path.lstrip('/')}"
    if origin != ssh or parsed.scheme != "http":
        yield drive_sdk
        return
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "git/config"
        config.parent.mkdir()
        subprocess.run(["git", "config", "--file", config, f"url.{ssh}.insteadOf", url], check=True)
        env["XDG_CONFIG_HOME"] = folder
        yield drive_sdk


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
    # upgrade. Resolve an already cached checkout from its UTF-8 files.
    if drive is None or env.get("NOMAD_PUB_OFFLINE") != "1":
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
    if (result.returncode or len(head) != 2 or head[1] != ref or not re.fullmatch("[0-9a-f]{40}", head[0])
            or not re.fullmatch("[0-9a-f]{40}", current or "") or current == head[0]
            or set(packages.values()) != {current}):
        yield
        return
    commit = head[0]
    cache = Path(env.get("PUB_CACHE") or Path(env["LOCALAPPDATA"]) / "Pub/Cache")
    if not (cache / "git" / f"photon-flutter-{commit}" / ".git").is_dir():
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
        checked([dart, "pub", "get", "--offline"], scratch, env)
        resolved = draft.read_bytes()
    if set(drive._drive_packages(resolved).values()) != {commit}:
        raise ValueError("网盘缓存与远端提交不一致")
    replace_lock(lock, original, resolved)
    try:
        # drive_sdk still checks the remote, package graph and Git checkout.
        yield
    finally:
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
    checked([sys.executable, "tools/build-windows-runtime.py", "--sdk", sdk], project, env)
    runtime = project / ".runtime"
    if not (runtime / "windows-x64/whisper/whisper-cli.exe").exists():
        checked([sys.executable, "tools/stage-whisper-runtime.py"], project, env)
    if not (runtime / "voice-runtime/windows-x64/kokoro_voice.exe").exists():
        checked([sys.executable, "tools/stage-kokoro-runtime.py", "--platform", "windows-x64"], project, env)
    checked([sys.executable, "tools/drive_sdk.py", "build", "windows", "--mode", variant], project, env)
    result = project / "apps/browser/build/windows/x64/runner" / variant.title()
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
            nomad.copy_payload_tree(product.parent, payload, "win")
        nomad.seal(payload, identity, {"kernelDeliveryId": delivery})
        return nomad.package(args, payload, identity) / product.name


def run(root, args, parser):
    target = args.os or fetch.HOST_OS
    if target not in CPUS or args.arch not in ("", CPUS[target]):
        parser.error("nomad_flutter 支持 mac/arm64 和 win/x64")
    if args.actions not in ([], ["build"], ["build", "package"]) or args.dmg or args.zip or args.link != "static":
        parser.error("nomad_flutter 仅支持静态 SDK 的 build 或 build package 动作")
    if (args.num is not None and args.num < 1) or args.keep < 0:
        parser.error("--num 必须大于 0，--keep 不能为负数")
    if args.env not in (None, "test") or args.no_netdisk:
        parser.error("nomad_flutter 使用默认 SIT 环境并包含网盘")
    project = root / "nomad_flutter"
    version = fetch.chromium_version()
    lock = read_json(project / "tools/sdk-lock.json")
    delivery = (lock["windowsX64"] if target == "win" else lock)["deliveryId"]
    if args.ver and args.ver != version:
        parser.error("指定版本与 Chromium 版本不一致")
    name = f"arupa-{target}-{CPUS[target]}-{delivery.replace('+', '-static-')}"
    sdk = (args.delivery or args.dist_dir / name).resolve()
    identity = {"project": "nomad_flutter", "os": target, "arch": CPUS[target],
                "version": version, "variant": args.variant, "env": "test"}
    print(f"[INFO] nomad_flutter {target}/{CPUS[target]} {args.variant} SIT SDK {sdk}", flush=True)
    if args.dry_run:
        if "package" in args.actions:
            print(f"[INFO] {args.dist_dir / nomad.delivery_base(identity)}-{args.num or '<n>'}")
        return 0
    if target != fetch.HOST_OS:
        parser.error(f"nomad_flutter {target} 需要对应平台宿主")
    env = dict(os.environ, ARUPA_SDK_ROOT=str(sdk), PYTHONUTF8="1")
    env.setdefault("FLUTTER_ROOT", str(project / ".tooling/flutter-sdk"))
    paths(env, Path(env["FLUTTER_ROOT"]) / "bin")
    try:
        check_delivery(sdk, project, target, version)
        with windows_build_lock(root), drive_environment(project, env) as drive:
            if target == "mac":
                product = build_mac(project, env, args.variant)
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
