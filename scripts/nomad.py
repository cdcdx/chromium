"""Browser build backends. GN remains the responsibility of the Arupa targets."""
from __future__ import annotations

import fnmatch
import glob
import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import deliveries
import fetch as F
import gen_arupa_desktop_abi
import kernel_facade
import kernel_oom_guard
from macos_dmg import prepare_dmg_tools
import netdisk
import release_symbols
import source_provenance
import toolchains


def mac_sdk_root(developer_dir=None):
    """取与当前 Xcode 工具链配套的 macOS SDK 路径。

    机器上同时装了版本更高的 Command Line Tools 时，clang 默认会把 -isysroot 解析到
    CommandLineTools/SDKs/MacOSX.sdk（例如 MacOSX 27），而 Xcode 自带的 ld/tapi 读不懂
    新 SDK 的 tbd，AOT 链接会报 “tapi error: malformed file / unknown architecture”。
    所以优先用 developer dir 下的 SDK，退回到 xcrun 的 macosx SDK。
    """
    roots = []
    if developer_dir:
        roots.append(Path(developer_dir))
    try:
        selected = subprocess.run(['xcode-select', '-p'], capture_output=True,
                                  text=True, check=False).stdout.strip()
        if selected:
            roots.append(Path(selected))
    except OSError:
        pass
    for root in roots:
        sdk = root / 'Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk'
        if sdk.is_dir():
            return str(sdk)
    try:
        sdk = subprocess.run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'],
                             capture_output=True, text=True, check=False).stdout.strip()
    except OSError:
        return None
    return sdk if sdk and Path(sdk).is_dir() else None


def prepare_dotnet(args, repo, project=None):
    executable = args.dotnet or toolchains.dotnet_executable(F.load_config())
    executable = os.path.expanduser(executable)
    if not F.DRY_RUN:
        resolved = shutil.which(executable)
        if not resolved:
            F.err('未找到 dotnet；请先 fetch dotnet，或用 --dotnet / dotnet_path 指定 .NET SDK')
        # Run in the repository so global.json participates in SDK selection.
        result = subprocess.run([resolved, '--version'], cwd=repo, capture_output=True, text=True)
        if result.returncode or not result.stdout.strip():
            F.err('没有可用的项目 .NET SDK（仅安装 Runtime 不够）；请检查 global.json。\n' + result.stderr.strip())
        if project and project.stat().st_size:
            frameworks = [element.text or '' for element in ET.parse(project).iter()
                          if element.tag.rsplit('}', 1)[-1] in ('TargetFramework', 'TargetFrameworks')]
            required = [tuple(map(int, match)) for value in frameworks
                        for match in re.findall(r'\bnet(\d+)\.(\d+)', value)]
            actual = re.match(r'(\d+)\.(\d+)', result.stdout.strip())
            if required and (not actual or tuple(map(int, actual.groups())) < max(required)):
                F.err(f'.NET SDK {result.stdout.strip()} 不支持项目目标 {", ".join(frameworks)}；'
                      '请先 bash fetch.sh dotnet（Windows 使用 .\\fetch.ps1 dotnet），或用 --dotnet 指定兼容 SDK')
        executable = resolved
        sdk_root = str(Path(resolved).resolve().parent)
        os.environ['DOTNET_ROOT'] = sdk_root
        os.environ['PATH'] = sdk_root + os.pathsep + os.environ.get('PATH', '')
        F.log(f'.NET SDK: {result.stdout.strip()} ({executable})')
    return executable


def prepare_web_tools(web):
    """Use npm's semver implementation; keep node and npm from the same install."""
    metadata = json.loads((web / 'package.json').read_text(encoding='utf-8'))
    required = metadata.get('engines', {}).get('node', '*')
    if F.DRY_RUN:
        F.log(f'(dry-run) 检查 Node.js/npm，Node 要求 {required}')
        return 'npm.cmd' if F.IS_WIN else 'npm'
    configured = F.cget(F.load_config(), 'node_path')
    current = shutil.which('node')
    candidates = [Path(configured).expanduser()] if configured else ([Path(current)] if current else [])
    if not configured:
        nvm = Path(os.environ.get('NVM_DIR', str(Path.home() / '.nvm')))
        def version_key(path):
            return tuple(map(int, re.findall(r'\d+', path.parent.parent.name)))
        candidates += sorted((nvm / 'versions/node').glob('v*/bin/node'), key=version_key, reverse=True)
    failures = []
    for node in dict.fromkeys(candidates):
        npm = node.parent / ('npm.cmd' if F.IS_WIN else 'npm')
        if not node.is_file() or not npm.is_file():
            failures.append(f'{node}: 缺少配套 node/npm')
            continue
        # npm.cmd is a launcher, while POSIX npm is normally a symlink to npm-cli.js.
        cli = node.parent / 'node_modules/npm/bin/npm-cli.js' if F.IS_WIN else npm.resolve()
        check = subprocess.run([str(node), '-e',
            'const s=require(require.resolve("semver",{paths:[process.argv[1]]}));'
            'console.log(process.version);process.exit(s.satisfies(process.version,process.argv[2])?0:1)',
            str(cli.parent), required], cwd=web, capture_output=True, text=True)
        if check.returncode:
            failures.append(f'{node}: {check.stdout.strip()} {check.stderr.strip()}')
            continue
        os.environ['PATH'] = str(node.parent) + os.pathsep + os.environ.get('PATH', '')
        F.log(f'Node.js: {check.stdout.strip()} ({node})，要求 {required}')
        F.run([npm, '--version'], web)
        return str(npm)
    F.err(f'WebUI 需要 Node.js {required} 和配套 npm；请安装兼容版本，或在 .env 设置 node_path。\n'
          + '\n'.join(failures))


# WebUI 安装：npm 默认只重试 2 次、不复用本地缓存，网络抖动（ETIMEDOUT/ECONNRESET）
# 就会整体失败；这里放宽超时与重试，并优先用缓存里已有的包。
NPM_INSTALL_FLAGS = ('--no-audit', '--no-fund', '--prefer-offline',
                     '--fetch-retries=5', '--fetch-retry-mintimeout=10000',
                     '--fetch-retry-maxtimeout=120000', '--fetch-timeout=600000')


def npm_install_command(npm, web):
    """npm ci/install 命令；`.env npm_registry` 可换镜像（默认仍用项目配置的源）。"""
    command = [npm, 'ci' if (web / 'package-lock.json').is_file() else 'install', *NPM_INSTALL_FLAGS]
    registry = F.cget(F.load_config(), 'npm_registry', 'NPM_REGISTRY')
    if registry:
        command.append(f'--registry={registry}')
    return command


def prepare_android_sdk(args, repo):
    cfg = F.load_config()
    local = repo / 'local.properties'
    local_sdk = ''
    if local.is_file():
        match = re.search(r'^\s*sdk\.dir\s*[=:]\s*(.*?)\s*$', local.read_text(), re.M)
        if match:
            local_sdk = re.sub(r'\\(.)', r'\1', match[1])
    explicit = str(args.android_sdk) if args.android_sdk else F.cget(cfg, 'android_home', 'android_sdk_root')
    bundled_sdk, bundled_jdk = toolchains.android_paths(cfg)
    selected = explicit or local_sdk or (str(bundled_sdk) if bundled_sdk.is_dir() else '')
    if F.DRY_RUN:
        F.log(f'(dry-run) 检查 Android SDK/JDK: {selected or "ANDROID_HOME 或 local.properties sdk.dir"}')
        return
    if not selected:
        F.err('未指定 Android SDK；请先 fetch android-sdk，或设置 --android-sdk、ANDROID_HOME、local.properties 的 sdk.dir')
    sdk = Path(selected).expanduser().resolve()
    if local_sdk:
        local_path = Path(local_sdk).expanduser()
        local_path = (local_path if local_path.is_absolute() else repo / local_path).resolve()
        if explicit and local_path != sdk:
            F.err(f'local.properties 的 sdk.dir 与指定 SDK 不一致，请先统一路径: {local_path} / {sdk}')
        if not explicit:
            sdk = local_path
    if not any((sdk / 'platforms').glob('android-*/android.jar')) or not any((sdk / 'build-tools').glob('*/aapt2')):
        F.err(f'Android SDK 不完整: {sdk}；请安装项目 compileSdk 对应的 platforms 和 build-tools')
    java_home = F.cget(cfg, 'java_home')
    if not java_home and (bundled_jdk / 'bin/javac').is_file():
        java_home = str(bundled_jdk)
    java = str(Path(java_home).expanduser() / 'bin/java') if java_home else 'java'
    javac = str(Path(java_home).expanduser() / 'bin/javac') if java_home else 'javac'
    if not shutil.which(java) or not shutil.which(javac):
        F.err('未找到完整 JDK；请安装项目要求的 JDK 并设置 JAVA_HOME（需要 java 和 javac）')
    result = subprocess.run([java, '-version'], capture_output=True, text=True)
    if result.returncode:
        F.err('JDK 无法运行: ' + result.stderr.strip())
    if java_home:
        os.environ['JAVA_HOME'] = str(Path(java_home).expanduser().resolve())
    os.environ['ANDROID_HOME'] = os.environ['ANDROID_SDK_ROOT'] = str(sdk)
    F.log(f'Android SDK: {sdk}')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def has_ditto():
    """macOS 专用：ditto 才能保住扩展属性（托管 DLL 的签名）与资源分支。"""
    return F.HOST_OS == 'mac' and shutil.which('ditto') is not None


def kernel_payload_ignore(target_os):
    """Exclude the retired built-in MiVPN pack from every SDK subtree."""
    native_host_ignore = shutil.ignore_patterns(
        'arupa_desktop.exe', 'arupa_kernel_host.exe') if target_os == 'win' else None

    def ignore(directory, names):
        excluded = [name for name in names if name.casefold() in ('mivpn_extension_resources.pak', 'mivpn-sdk')]
        if native_host_ignore:
            excluded.extend(native_host_ignore(directory, names))
        return excluded

    return ignore


def copy_payload_tree(source, destination, target_os):
    # On macOS, signatures of managed DLLs live in extended attributes.
    # Python shutil on Apple's Python does not preserve them; ditto also
    # preserves bundle symlinks and resource forks. 缺少 ditto 时退回
    # shutil，避免在非 macOS 宿主上直接失败。
    if target_os == 'mac' and has_ditto():
        F.run(['ditto', source, destination])
    else:
        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)


def delivery(root, args, target_os, arch, version):
    if args.delivery:
        path = args.delivery.expanduser().resolve()
    else:
        pattern = re.compile(re.escape(f'arupa-{target_os}-{arch}-{version}-static-') + r'(\d+)$')
        choices = [(int(m[1]), p) for p in (root / 'dist').glob('*')
                   if p.is_dir() and (m := pattern.fullmatch(p.name))]
        if not choices:
            F.err('没有匹配的桌面内核交付包；先构建 arupa_desktop，或使用 --delivery 指定')
        path = max(choices, key=lambda pair: pair[0])[1]
    library = {'win': 'arupa_kernel.dll', 'mac': 'libarupa_kernel.dylib', 'linux': 'libarupa_kernel.so'}[target_os]
    mark = path / 'kernel/.arupa-version'
    if not (path / 'kernel' / library).is_file() or not mark.is_file():
        F.err(f'内核交付包不完整: {path}')
    if mark.read_text().strip() != version:
        F.err(f'内核交付版本与 --ver 不一致: {path}')
    return path


def validate_windows_native_host(delivery_root):
    """Validate the immutable SDK-owned browser/child bootstrap pair."""
    host = delivery_root / 'kernel/arupa_kernel_host.exe'
    child = delivery_root / 'kernel/arupa_render.exe'
    gate = delivery_root / 'tools/verify_transfer_delivery.py'
    if not host.is_file():
        F.err(f'Windows 内核交付缺少浏览器进程薄壳: {host}')
    if not child.is_file():
        F.err(f'Windows 内核交付缺少子进程薄壳: {child}')
    if (delivery_root / 'kernel/arupa_desktop.exe').exists():
        F.err('Windows DLL 交付不得包含大型 arupa_desktop.exe')
    if not gate.is_file():
        F.err(f'内核交付缺少原生主镜像校验工具: {gate}')
    if F.DRY_RUN:
        F.log(f'(dry-run) 校验 Windows SDK 原生薄壳: {host}')
        return
    F.run([sys.executable, gate, '--library', delivery_root / 'kernel/arupa_kernel.dll',
           '--platform', 'win', '--require-dll-bootstrap'])


def desktop_project(repo, target_os, explicit):
    if explicit:
        path = explicit.expanduser().resolve()
    else:
        folder = {'win': 'NomadBrowser.Avalonia', 'mac': 'NomadBrowser.Avalonia.Mac',
                  'linux': 'NomadBrowser.Avalonia.Linux'}[target_os]
        path = repo / folder / (folder + '.csproj')
    if not path.is_file():
        F.err(f'Missing browser project: {path}; please fetch nomad_desktop or use the --pc-project flag')
    return path


LINUX_KERNELHOST_PROJ = ('Posix', 'NomadBrowser.Linux.KernelHost', 'NomadBrowser.Linux.KernelHost.csproj')
LINUX_KERNELHOST_EXE = 'NomadBrowser.Linux.KernelHost'


# 三端 OOP 宿主共享业务源。Windows 额外编入原有系统技能后端；其余源必须相同。
KERNELHOST_PROJ = {
    'mac': ('Mac', 'NomadBrowser.Mac.KernelHost', 'NomadBrowser.Mac.KernelHost.csproj'),
    'linux': LINUX_KERNELHOST_PROJ,
    'win': ('Windows', 'NomadBrowser.Windows.KernelHost', 'NomadBrowser.Windows.KernelHost.csproj'),
}
# 仅允许 Windows 独有的宿主编译源。技能实现与接口已改为三端共享（ArupaNativeSkills
# 在 Linux 侧条件编译为空），不能再列入此表，否则会被从 Windows 集合里减掉而误报缺失。
WINDOWS_KERNELHOST_EXTRA_SOURCES = (
    # 扩展事件监听清单只有 Windows 宿主走原生 P/Invoke 读取；共享调用点已用
    # #if WINDOWS 限定，mac/linux 不参与编译。
    'Windows/NomadBrowser.Windows.KernelHost/ArupaKernel.StartupListeners.cs',
)


def kernelhost_sources(project):
    """宿主工程参与编译的 .cs 全路径集合（展开 glob，并补上 SDK 默认 glob 的工程内源）。"""
    project = project.resolve()
    root = str(project.parent)
    sources = set()
    def elements(path, visited=None):
        visited = set() if visited is None else visited
        path = path.resolve()
        if path in visited: return
        visited.add(path)
        for element in ET.parse(path).iter():
            if element.tag.rsplit('}', 1)[-1] == 'Import':
                imported = element.get('Project', '').replace('\\', '/')
                if imported and '$(' not in imported:
                    target = path.parent / imported
                    if target.is_file(): yield from elements(target, visited)
            yield element
    for element in elements(project):
        if element.tag.rsplit('}', 1)[-1] != 'Compile':
            continue
        include = (element.get('Include') or '').strip().replace('\\', '/')
        if not include:
            continue
        if '$(' in include:
            # 交付派生的 wrapper 源（$(ArupaManagedWrapperDir)/Interop.cs …）：两个工程取的是
            # 同一份交付，按「交付内文件名」对齐即可，不解析 MSBuild 变量。
            sources.add('$delivery/' + include.rsplit('/', 1)[-1])
            continue
        excludes = [os.path.normpath(os.path.join(root, item.strip().replace('\\', '/')))
                    for item in (element.get('Exclude') or '').split(';') if item.strip()]
        pattern = os.path.normpath(os.path.join(root, include))
        for hit in glob.glob(pattern, recursive=True):
            hit = os.path.normpath(hit)
            if not os.path.isfile(hit) or any(fnmatch.fnmatch(hit, ex) for ex in excludes):
                continue
            sources.add(os.path.realpath(hit))
    # SDK 默认 glob：工程目录下所有 .cs（bin/obj 除外）。Mac 工程自己的业务源就靠它进来、
    # 在 csproj 里并不出现，必须显式补上，否则两边天然的差集会被误报成「漂移」。
    for path in project.parent.rglob('*.cs'):
        if {'bin', 'obj'}.isdisjoint(path.relative_to(project.parent).parts):
            sources.add(str(path.resolve()))
    return sources


def check_kernelhost_source_parity(repo):
    """在构建前核对共享宿主源；允许明确列出的 Windows 系统后端。"""
    sources = {}
    for platform, parts in KERNELHOST_PROJ.items():
        project = repo.joinpath(*parts)
        if not project.is_file():
            if platform == 'win':
                continue  # Compatibility for source snapshots predating the Windows host.
            F.log(f'Kernel host source parity: skip (missing project {platform} project: {project}')
            return
        sources[platform] = kernelhost_sources(project)
    if 'win' in sources:
        sources['win'] -= {str((repo / name).resolve()) for name in WINDOWS_KERNELHOST_EXTRA_SOURCES}
    detail = []
    for platform, current in sources.items():
        missing = sorted(sources['mac'] - current)
        extra = sorted(current - sources['mac'])
        if missing: detail.append(f'{platform} missing: ' + ', '.join(missing))
        if extra: detail.append(f'{platform} unexpected: ' + ', '.join(extra))
    if detail:
        F.err('Kernel hosts must compile the same shared source code: ' + '; '.join(detail))
    F.log(f'Kernel host source parity: {len(sources["mac"])} shared source files match across {", ".join(sources)}')


def publish_linux_kernelhost(repo, kernel_dir, dotnet, cfg, rid, props):
    """把 OOP 内核宿主发布进 Linux 便携包的 arupa-desktop/（即 UI 侧的 ArupaDir）。

    三端均使用独立 KernelHost 加动态内核库。Windows 的原生小入口另行完成沙箱引导；
    Linux 与 Mac 通过共享宿主启动，并保留各平台的子进程薄壳。

    为什么装进 arupa-desktop/ 而不是别处（两条硬约束各钉一个）：
      · 宿主自己：NomadBrowser.Avalonia.Linux/Program.cs::ResolveKernelHostPath 按
        <ArupaDir>/NomadBrowser.Linux.KernelHost 探，而 ArupaDir 就是便携包的 arupa-desktop/；
      · chromium：按**主可执行文件所在目录**找 icudtl.dat 与 *.pak，宿主必须与内核件同目录。

    自包含策略与主程序保持一致（主程序用 --self-contained true）：宿主要是不自包含，就得依赖
    机器上另装 .NET 10 运行时，与"便携包"语义冲突。
    """
    project = repo.joinpath(*LINUX_KERNELHOST_PROJ)
    if not project.is_file():
        F.err(f'缺少 Linux 内核宿主工程 {project} —— 交付里不会有 {LINUX_KERNELHOST_EXE}，'
              'OOP 形态起不来内核（UI 侧会报找不到宿主）')
    # -f net10.0：与主程序同样的理由（多 TFM 工程 publish 不带 -f 会 NETSDK1047）。
    F.run([dotnet, 'publish', project, '-c', cfg, '-r', rid, '-f', 'net10.0',
           '--self-contained', 'true', '-o', kernel_dir, *props], repo)
    exe = kernel_dir / LINUX_KERNELHOST_EXE
    if not exe.is_file():
        F.err(f'{LINUX_KERNELHOST_EXE} 没有发布出来（{kernel_dir}）—— 无扩展名的 apphost 缺失，'
              '启动时 OOP 形态起不来内核')
    exe.chmod(0o755)        # zip/tar 往返会丢可执行位，显式补一次
    F.log(f'内核宿主: arupa-desktop/{LINUX_KERNELHOST_EXE}（{exe.stat().st_size / 1048576:.1f} MB）')


# 桌面集成安装脚本。用 raw 字符串：脚本里 sed 的反斜杠必须原样落到文件里。
LINUX_DESKTOP_INSTALLER = r"""#!/usr/bin/env bash
# 把便携包注册到当前用户的桌面环境：不需要 root、不碰系统目录、不改默认浏览器。
# 只写 $XDG_DATA_HOME（默认 ~/.local/share），可重复执行。
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
DESKTOP_ID="nomadbrowser.desktop"
APP_DEST="$DATA_DIR/applications"
ICON_DEST="$DATA_DIR/icons/hicolor/256x256/apps"
TEMPLATE="$APP_DIR/nomadbrowser.desktop.in"

if [ ! -x "$APP_DIR/NomadBrowser" ]; then
  echo "[ERROR] 找不到可执行文件 $APP_DIR/NomadBrowser；请先完整解压交付包。" >&2
  exit 1
fi
if [ ! -f "$TEMPLATE" ]; then
  echo "[ERROR] 找不到模板 $TEMPLATE" >&2
  exit 1
fi

mkdir -p "$APP_DEST" "$ICON_DEST"

# Exec 必须是绝对路径。路径可能含空格（模板里已用双引号包住）与 sed 特殊字符 & | \（转义掉）。
EXEC_PATH="$APP_DIR/run.sh"
ESCAPED="$(printf '%s' "$EXEC_PATH" | sed 's/[&|\\]/\\&/g')"
sed "s|@EXEC@|$ESCAPED|" "$TEMPLATE" > "$APP_DEST/$DESKTOP_ID.tmp"
mv -f "$APP_DEST/$DESKTOP_ID.tmp" "$APP_DEST/$DESKTOP_ID"
cp -f "$APP_DIR/nomadbrowser.png" "$ICON_DEST/nomadbrowser.png"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APP_DEST" >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$DATA_DIR/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "已注册桌面条目: $APP_DEST/$DESKTOP_ID"
echo "启动器里应出现「逐风浏览器」；设为默认浏览器请在应用内或系统设置中操作。"
"""


LINUX_SANDBOX_INSTALLER = r"""#!/usr/bin/env bash
# Provision Chromium's supported SUID sandbox fallback for Linux hosts where
# AppArmor restricts unprivileged user namespaces. Run once after extracting
# or moving the portable bundle. This script deliberately never weakens the
# browser with --no-sandbox.
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
HELPERS=("$APP_DIR/arupa-desktop/chrome-sandbox")
if [ -d "$APP_DIR/Modules/Netdisk" ]; then
  HELPERS+=("$APP_DIR/Modules/Netdisk/Electron/chrome-sandbox")
fi

if [ "${EUID}" -ne 0 ]; then
  echo "[ERROR] 需要 root 设置 SUID sandbox；请执行: sudo \"$0\"" >&2
  exit 1
fi
for HELPER in "${HELPERS[@]}"; do
  if [ ! -f "$HELPER" ] || [ ! -x "$HELPER" ]; then
    echo "[ERROR] 找不到 Chromium sandbox helper: $HELPER" >&2
    exit 1
  fi
done

for HELPER in "${HELPERS[@]}"; do
  chown root:root "$HELPER"
  chmod 4755 "$HELPER"

  owner="$(stat -c '%U:%G' "$HELPER")"
  mode="$(stat -c '%a' "$HELPER")"
  if [ "$owner" != "root:root" ] || [ "$mode" != "4755" ]; then
    echo "[ERROR] sandbox helper 校验失败: owner=$owner mode=$mode" >&2
    exit 1
  fi
  echo "Linux SUID sandbox 已启用: $HELPER ($owner $mode)"
done
"""


def write_linux_desktop_integration(repo, payload):
    """写 Linux 桌面集成件到便携包根：.desktop 模板 + 安装脚本 + 图标。

    为什么是缺口而不是锦上添花：
      · Core/Platform/Linux/LinuxDefaultBrowserService 按 .desktop 的 id 查询/设置默认浏览器
        （默认 id 就是 nomadbrowser.desktop），其文件头声明「便携包的 .desktop 由打包层交付」
        —— 而此前打包层并不产出它，"设为默认浏览器"在任何机器上都不可能成功；
      · MimeType 里的 x-scheme-handler/* 决定应用能否被系统选为 http/https 处理器；
      · StartupWMClass 决定窗口能否归到启动器图标下（否则任务栏会出现两个图标）。

    为什么是「模板 + 安装脚本」而不是直接放可用的 .desktop：freedesktop 规定 Exec 必须是
    绝对路径（不会相对 .desktop 所在目录解析），而便携包解压到哪在打包时无从得知 ——
    只能由安装脚本在目标机上把真实路径填进模板。
    """
    template = payload / 'nomadbrowser.desktop.in'
    template.write_text(
        '[Desktop Entry]\n'
        'Type=Application\n'
        'Version=1.0\n'
        'Name=逐风浏览器\n'
        'Name[en]=Nomad Browser\n'
        'GenericName=Web Browser\n'
        'Comment=智能浏览器\n'
        'Exec="@EXEC@" %u\n'
        'TryExec=@EXEC@\n'
        'Icon=nomadbrowser\n'
        'Terminal=false\n'
        'Categories=Network;WebBrowser;\n'
        # 与 xdg-settings 那条路配套：有这些 MimeType 才可能被选为默认处理器。
        'MimeType=x-scheme-handler/http;x-scheme-handler/https;'
        'x-scheme-handler/about;x-scheme-handler/unknown;text/html;application/pdf;text/markdown;\n'
        'StartupNotify=true\n'
        # Avalonia 在 X11 下用入口程序集名作 WM_CLASS（本工程 AssemblyName=NomadBrowser）。
        'StartupWMClass=NomadBrowser\n', encoding='utf-8')

    icon = repo / 'NomadBrowser.Avalonia' / 'Assets' / 'logo.png'
    if not icon.is_file():
        F.err(f'缺少桌面图标源: {icon}')
    shutil.copy2(icon, payload / 'nomadbrowser.png')

    installer = payload / 'install-desktop.sh'
    installer.write_text(LINUX_DESKTOP_INSTALLER, encoding='utf-8')
    installer.chmod(0o755)
    sandbox_installer = payload / 'install-linux-sandbox.sh'
    sandbox_installer.write_text(LINUX_SANDBOX_INSTALLER, encoding='utf-8')
    sandbox_installer.chmod(0o755)
    F.log('桌面集成: nomadbrowser.desktop.in + install-desktop.sh + install-linux-sandbox.sh + nomadbrowser.png')


def prune_foreign_native_runtimes(payload, rid):
    """便携包里只保留 runtimes/<rid>/，删掉其他平台的原生库目录。

    根因：Whisper.net.Runtime 用 build/*.targets 逐条 <None Include> 拷贝原生库，
    绕过了 NuGet 对 runtimes/<rid>/native 的 RID 筛选 —— 于是**所有平台**的
    .so/.dylib/.dll（含 macOS 与 Windows）都被塞进包。这些目录不在 .NET 的原生库
    搜索路径里（只按当前 RID 解析，我们的 LinuxNativeLibraryResolver 也只指向内核目录），
    运行时永远不会被加载，纯属体积浪费：x64 Linux 包实测 runtimes/ 共 111 MB，
    其中只有 27 MB（linux-x64）有用。

    必须在 save_output/seal 之前调用，让清单与 SHA256SUMS 覆盖裁剪后的真实文件集。
    """
    keep = rid                    # 只应在 Linux 分支调用，rid = linux-<arch>
    if not keep.startswith('linux-'):
        return
    runtimes = payload / 'runtimes'
    if not runtimes.is_dir():
        return

    released = 0
    for child in sorted(runtimes.iterdir()):
        if not child.is_dir() or child.name == keep:
            continue
        size = sum(item.stat().st_size for item in child.rglob('*') if item.is_file())
        shutil.rmtree(child)
        released += size
        F.log(f'裁剪外来原生库: runtimes/{child.name}（{size / 1048576:.1f} MB）')

    # 布局变化时宁可响亮失败，也不要发出一个没有本地 ASR 原生库的包。
    required = runtimes / keep / 'libwhisper.so'
    if not required.is_file():
        F.err(f'裁剪后缺少 {required.relative_to(payload)}；'
              '原生库布局已变，请更新 prune_foreign_native_runtimes 的保留规则')
    if released:
        F.log(f'原生库裁剪合计释放 {released / 1048576:.1f} MB（保留 runtimes/{keep}）')


MIN_FACADE_BYTES = 50_000          # ~4KB 的是 ref/reference-only 程序集（只有签名没有实现）


def _run_facade_command(command, cwd):
    """门面重建的命令执行器：失败返回 False，不在这里终止流程（由调用方决定）。"""
    try:
        F.run(command, cwd)
    except Exception:                                # noqa: BLE001
        return False
    return True


def refresh_kernel_facade(dotnet, kernel, repo, cfg, arch, restore_props):
    """按交付自带的门面源码重建 ArupaKernel.dll，返回稳定副本（或 None）。

    交付里的门面 DLL 有两个会咬人的状态，都会让宿主编译撞 CS0117/CS1061/CS0246：
      · 比它旁边的源码旧 —— 内核仓改了 package/desktop/dotnet/*.cs 却没重编就出包；
      · 被出包/外部进程还原成 ref 程序集（~4KB，只有签名）。

    内核交付已经由 SHA256SUMS.txt 封存，消费方不得就地补写 DLL/摘要。这里先把
    dotnet 源码和摘要所需的内核上下文复制到临时目录，再运行 kernel_facade.ensure，
    最后只把验证过的 DLL 同步到 PC 仓的稳定缓存。这样重建门面不会污染交付清单。

    判"要不要重建"交给 scripts/kernel_facade：按**源码内容摘要**（侧车
    .facade-source.sha256），不按 mtime。构建命令也由它给（绝不能 `-o
    <门面工程自己的目录>`：SDK 会把 .cs 全排除，编出 4KB 空程序集）。
    """
    source = kernel / 'dotnet'
    # PC 仓内的稳定副本与交付顶层必须同一份：Directory.Build.targets 的回落告警就是这么要求的。
    stable = repo / 'build' / 'kernel-facade' / kernel_facade.ASSEMBLY_NAME

    def sync_stable(path):
        if not path or not kernel_facade.facade_ok(path):
            return None
        try:
            stable.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, stable)
            return stable
        except OSError as error:
            F.log(f'稳定副本同步失败（不影响本次构建）: {stable}: {error}')
        return None

    if F.DRY_RUN:
        F.log(f'(dry-run) 在临时副本重建交付门面: {source}')
        check_managed_facade_abi(kernel)
        return stable if kernel_facade.facade_ok(stable) else None

    with tempfile.TemporaryDirectory(prefix='arupa-facade-') as temporary:
        staged_root = Path(temporary) / 'delivery'
        staged = staged_root / 'dotnet'
        shutil.copytree(source, staged)
        for relative in kernel_facade.KERNEL_CONTEXT_FILES:
            original = kernel / relative
            if original.is_file():
                target = staged_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, target)

        top = staged / kernel_facade.ASSEMBLY_NAME
        result = kernel_facade.ensure(
            staged, dotnet, cfg=cfg, arch=arch, extra_props=restore_props,
            runner=_run_facade_command, cwd=repo, dry_run=False,
            drop_on_failure=False)
        if result.state == 'current':
            F.log(f'临时门面与源码一致（{top.stat().st_size}B）')
        elif result.state == 'rebuilt':
            F.log(f'临时门面重建完成（{top.stat().st_size}B）'
                  + (f' —— {result.detail}' if result.detail else ''))
        else:
            F.log(f'临时门面未重建（{result.text}）')
        facade = sync_stable(result.path if result.path is not None else top)

    check_managed_facade_abi(kernel)
    return facade


def check_managed_facade_abi(kernel):
    """交付门面的 ABI 面必须由它自带的 C 头派生（见 scripts/gen_arupa_desktop_abi.py）。

    内核加了枚举值/能力（如 ARUPA_INTERCEPT_BLOCK_REQUEST=2 与 request.block.v1）而门面
    没跟上时，宿主要等到编译期才撞 CS0117 —— 那句"未包含 BlockRequest 的定义"完全指不到
    病根，每次内核更新都要重新查一遍（2026-10-11 static-25 实证）。这里把判据挪到构建早期：
    生成物与交付自带 C 头不同源 → 直接拒绝；旧布局交付（枚举手写在 wrapper 里）只提示不拦。
    """
    problems = gen_arupa_desktop_abi.parity_refusals(kernel)
    if problems:
        for problem in problems:
            F.err(f'[arupa-facade] {problem}')
    for note in gen_arupa_desktop_abi.parity_warnings(kernel):
        F.log(f'[i] {note}')


def discard_stage(stage):
    """回收 stage 里已不再被引用的构建中间物（交付物此时已被 save_output 搬走）。

    mac 分支把三类产物都塞进同一个 stage：`-o` 的 payload/、MacDistRoot 的 bundles/
    （kernelhost-publish / main-publish / media-tool 与那个 .app）、BaseOutputPath 的 local/，
    合计 1GB+、上万文件。win/linux 只有 payload/ 且会被 save_output 的 rename 搬空，所以天然
    是空壳、收尾能直接删；mac 不清就永远超过 finally 的「残留 > 40 就改名搁置」阈值，
    于是每构建一次都在 out/ 留下一份无人再删的 `.publish-*.trash-*`。
    删除走 deliveries.remove_path：独立会话子进程，删除闸门拒绝时只返回 False，不牵连构建；
    失败的构建本来就要重跑，这里的中间物删掉不会丢需要的东西。"""
    for dead in (stage / 'bundles', stage / 'local', stage / 'payload', stage / 'delivery'):
        if dead.exists():
            deliveries.remove_path(dead)


UPDATE_SDK_PACKAGES = (
    'NomadBrowser.Update.Contracts',
    'NomadBrowser.Update.Security',
    'NomadBrowser.Update.Packaging',
    'NomadBrowser.Update.Agent',
)


def update_sdk_version(repo):
    """读 Config/UpdateSdk.props 里钉住的独立更新 SDK 版本；没有该文件的分支返回 None。"""
    props = repo / 'Config' / 'UpdateSdk.props'
    if not props.is_file():
        return None
    for element in ET.parse(props).iter():
        if element.tag.rsplit('}', 1)[-1] == 'NomadUpdateSdkVersion':
            return (element.text or '').strip() or None
    return None


def global_packages_directory(dotnet, repo):
    if os.environ.get('NUGET_PACKAGES'):
        return Path(os.environ['NUGET_PACKAGES']).expanduser()
    result = subprocess.run([dotnet, 'nuget', 'locals', 'global-packages', '--list'],
                            cwd=repo, capture_output=True, text=True)
    match = re.search(r'global-packages:\s*(.+)', result.stdout)
    if match:
        return Path(match.group(1).strip()).expanduser()
    return Path.home() / '.nuget' / 'packages'


def restore_update_sdk(dotnet, version, sources, credentials=None):
    """用临时探针工程把独立更新 SDK 还原进全局缓存，顺带补齐它的依赖。

    探针工程放在临时目录而不是仓库里：仓库的 Directory.Build.props / global.json
    会改掉目标框架与 SDK 选择，这里只要「能把包拉下来」这一件事。"""
    with tempfile.TemporaryDirectory(prefix='nomad-update-sdk-') as stage:
        stage = Path(stage)
        references = '\n'.join(f'    <PackageReference Include="{name}" Version="[{version}]" />'
                               for name in UPDATE_SDK_PACKAGES)
        (stage / 'probe.csproj').write_text(
            '<Project Sdk="Microsoft.NET.Sdk">\n'
            '  <PropertyGroup>\n'
            '    <TargetFramework>net10.0</TargetFramework>\n'
            '    <EnableDefaultCompileItems>false</EnableDefaultCompileItems>\n'
            '  </PropertyGroup>\n'
            '  <ItemGroup>\n'
            f'{references}\n'
            '  </ItemGroup>\n'
            '</Project>\n', encoding='utf-8')
        entries = '\n'.join(f'    <add key="{name}" value="{xml_escape(url)}" />' for name, url in sources)
        credential_xml = ''
        if credentials:
            values = {}
            for item in credentials.split(';'):
                key, _, value = item.partition('=')
                if key.strip() and value:
                    values[key.strip()] = value.strip()
            if 'Username' in values and 'Password' in values:
                adds = '\n'.join(f'      <add key="{key}" value="{xml_escape(value)}" />'
                                 for key, value in values.items())
                credential_xml = ('  <packageSourceCredentials>\n'
                                  f'    <{sources[0][0]}>\n{adds}\n    </{sources[0][0]}>\n'
                                  '  </packageSourceCredentials>\n')
        (stage / 'nuget.config').write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<configuration>\n'
            '  <packageSources>\n'
            '    <clear />\n'
            f'{entries}\n'
            '  </packageSources>\n'
            f'{credential_xml}'
            '</configuration>\n', encoding='utf-8')
        result = subprocess.run([dotnet, 'restore', str(stage / 'probe.csproj'),
                                 '--configfile', str(stage / 'nuget.config'), '--nologo'],
                                cwd=stage, capture_output=True, text=True)
        if result.returncode:
            detail = (result.stdout + result.stderr).strip()
            F.err('独立更新 SDK 还原失败（{0}）:\n{1}'.format(version, detail[-4000:]))


def copy_bundled_update_sdk(bundled, target, version):
    """把仓库钉版的 Dependencies/UpdateSdk/<version> 包复制到本地 feed。

    有 manifest.json 时按它校验大小和 sha256（与 Scripts/ci/prepare-update-sdk.mjs
    的校验一致），目标文件名统一小写，兼容 nuget.config 与全局缓存约定。"""
    manifest_file = bundled / 'manifest.json'
    entries = {}
    if manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
        if manifest.get('version') != version:
            F.err(f'Dependencies/UpdateSdk/{version}/manifest.json 的版本是 {manifest.get("version")}，'
                  f'与 Config/UpdateSdk.props 的 {version} 不一致')
        entries = {item['name']: item for item in manifest.get('files', [])}
    found = {item.name: item for item in bundled.glob('*.nupkg')}
    for name in UPDATE_SDK_PACKAGES:
        expected = f'{name}.{version}.nupkg'
        source = next((item for key, item in found.items() if key.lower() == expected.lower()), None)
        if source is None:
            return False
        entry = entries.get(source.name)
        if entry:
            data = source.read_bytes()
            if len(data) != entry.get('size') or hashlib.sha256(data).hexdigest() != entry.get('sha256'):
                F.err(f'Dependencies/UpdateSdk/{version}/{source.name} 与 manifest.json 记录的大小或 sha256 不匹配')
        shutil.copy2(source, target / expected.lower())
    return True


def prepare_update_sdk(repo, dotnet):
    """补齐独立更新 SDK 包：本地 feed + 全局 NuGet 缓存。

    v1.3.0 起更新器改为消费 backend 发布的 NomadBrowser.Update.* 包，而本仓库的
    restore 走 build/nuget.config（只有 nuget.org）—— 私有包只能在全局缓存里命中。
    包来源依次为：Dependencies/UpdateSdk/<version>（仓库钉版，manifest 校验）、
    NOMAD_UPDATE_SDK_FEED（私有源再加 NOMAD_UPDATE_SDK_CREDENTIALS）、已有本地 feed。"""
    version = update_sdk_version(repo)
    if not version or F.DRY_RUN:
        return
    target = repo / 'artifacts' / 'update-sdk' / 'packages'
    bundled = repo / 'Dependencies' / 'UpdateSdk' / version
    cache = global_packages_directory(dotnet, repo)
    target.mkdir(parents=True, exist_ok=True)
    # nomad_updateserver/start.sh 用 dotnet pack 直接输出到这个目录，文件名沿用
    # PackageId 的大小写（NomadBrowser.Update.Agent.0.1.19.nupkg）；统一改成小写，
    # 与 NuGet 全局缓存及下面的文件名约定保持一致。
    for item in target.glob('*.nupkg'):
        if item.name != item.name.lower():
            item.rename(target / item.name.lower())

    def present():
        return all((target / f'{name.lower()}.{version}.nupkg').is_file()
                   for name in UPDATE_SDK_PACKAGES)

    def cached():
        return all((cache / name.lower() / version / f'{name.lower()}.{version}.nupkg').is_file()
                   for name in UPDATE_SDK_PACKAGES)

    if not present() and bundled.is_dir() and copy_bundled_update_sdk(bundled, target, version):
        F.log(f'使用仓库自带 SDK {version}: {bundled}')
    if not present():
        feed = os.environ.get('NOMAD_UPDATE_SDK_FEED', '').strip()
        if not feed:
            F.err(f'缺少独立更新 SDK {version}: {", ".join(UPDATE_SDK_PACKAGES)}\n'
                  f'  release 出包用的 build/nuget.config 只挂 nuget.org，这些私有包只能在全局缓存里命中。\n'
                  f'  请把四个包（附 manifest.json）放进 {bundled}，或设置 NOMAD_UPDATE_SDK_FEED'
                  f'（私有源再加 NOMAD_UPDATE_SDK_CREDENTIALS），或直接放进 {target}')
        F.log(f'还原独立更新 SDK {version}: {feed}')
        restore_update_sdk(dotnet, version, [('update-sdk', feed)],
                           os.environ.get('NOMAD_UPDATE_SDK_CREDENTIALS'))
    if not cached():
        F.log(f'预热 NuGet 全局缓存（本地 feed: {target}）')
        restore_update_sdk(dotnet, version,
                           [('update-sdk-local', str(target)), ('nuget.org', 'https://api.nuget.org/v3/index.json')])
    for name in UPDATE_SDK_PACKAGES:
        source = cache / name.lower() / version / f'{name.lower()}.{version}.nupkg'
        destination = target / source.name
        if source.is_file() and not destination.is_file():
            shutil.copy2(source, destination)


def desktop_build(root, args, target_os, arch, version, output):
    repo = root / 'nomad_desktop'
    if target_os in ('mac', 'linux'):
        # 共享源清单先对齐：Linux 侧的编译错误要到最后的宿主 publish 才冒出来，
        # 在这里失败等于省掉一次满程构建（判据见 check_kernelhost_source_parity）。
        check_kernelhost_source_parity(repo)
    # 上一次构建替换输出时会就地把旧输出改名搁置（`<name>.trash-*`，整份近 800MB），
    # 正常路径下它只在 package 里才被清 —— 只跑 build 的人会一路堆到盘满。
    # 构建开始时就回收：此时它是「更早那份输出」的墓碑，与本次要用的 out/<name> 无关。
    if not F.DRY_RUN:
        deliveries.clean_trash_directories(output.parent)
    # 命令行标志是 --pc-project，对应 argparse 属性 args.pc_project。
    project = desktop_project(repo, target_os, args.pc_project)
    nuget_config = (args.nuget_config or Path(__file__).resolve().parent.parent / 'build/nuget.config').expanduser().resolve()
    if not nuget_config.is_file():
        F.err(f'NuGet 配置不存在: {nuget_config}')
    try:
        ET.parse(nuget_config)
    except ET.ParseError as exc:
        F.err(f'NuGet 配置 XML 无效: {nuget_config}: {exc}')
    restore_props = [f'-p:RestoreConfigFile={nuget_config}']
    F.log(f'NuGet 配置: {nuget_config}')
    kernel = delivery(root, args, target_os, arch, version)
    if target_os == 'win':
        validate_windows_native_host(kernel)
    rid = f'{"osx" if target_os == "mac" else target_os}-{arch}'
    if target_os == 'linux' and arch == 'x86':
        F.log('Linux x86 发布要求项目提供 linux-x86 运行时及原生依赖；官方 .NET SDK 无法保证支持')
    cfg = args.variant.capitalize()
    if target_os == 'mac':
        # 必须在第一个 dotnet 进程启动前写好：MSBuild 服务器会沿用首次启动时的环境，
        # 之后再改 os.environ 只会影响 MSBuild 自己，不会传给 Exec 派生的子编译。
        developer_dir = os.environ.get('DEVELOPER_DIR') or F.cget(F.load_config(), 'chromium_developer_dir')
        if developer_dir:
            os.environ['DEVELOPER_DIR'] = developer_dir
        # Apple 的 /usr/bin/python3 桩会把 SDKROOT 设成 CommandLineTools 下的默认 SDK（可能是
        # 比 Xcode 更新的 MacOSX 27）。AOT（Updater/伴随进程）的链接用 PATH 里的 clang，
        # 继承这个 SDK 后 Xcode 自带的 ld/tapi 读不懂新 SDK 的 tbd，报
        # “tapi error: malformed file / unknown architecture”。这里一律覆盖成工具链自带 SDK。
        sdk = mac_sdk_root(developer_dir)
        if sdk:
            os.environ['SDKROOT'] = sdk
        os.environ.setdefault('MSBUILDDISABLENODEREUSE', '1')
        os.environ.setdefault('DOTNET_CLI_USE_MSBUILD_SERVER', '0')
    if target_os == 'linux':
        # .NET 10/Roslyn 在连续 publish 后复用旧 MSBuild 节点，偶发在写 PE 元数据时
        # 触发 AccessViolationException。Linux 发布包含主程序和独立 KernelHost 两次
        # publish，禁用节点/编译服务器复用可隔离两次编译，也避免失败节点污染下次构建。
        os.environ.setdefault('MSBUILDDISABLENODEREUSE', '1')
        os.environ.setdefault('DOTNET_CLI_USE_MSBUILD_SERVER', '0')
    dotnet = prepare_dotnet(args, repo, project)
    prepare_update_sdk(repo, dotnet)
    props = [f'-p:ArupaDeliveryRoot={kernel}', f'-p:ArupaSdkDir={kernel}',
             f'-p:Platform={arch}', '-p:UseSharedCompilation=false', *restore_props]
    if target_os == 'mac':
        props += ['-p:BuildMac=true', f'-p:MacRuntimeIdentifier={rid}']
        # 签名门禁（NomadBrowser.Avalonia.Mac/build/mac-bundle.targets 的
        # ValidateMacSigningIdentity）：正式包需 Developer ID(MacCodeSignIdentity)，
        # 本机/CI 测试需显式 MacAllowAdHocSigning=true。统一入口此前两者都不带，
        # Release 打包会在门禁处直接报错。这里与 Scripts/macos/package.py 对齐：
        # 有 identity 就带 identity，否则 ad-hoc（临时签名，不保证跨版本钥匙串延续）。
        identity = F.cget(F.load_config(), 'mac_code_sign_identity')
        if identity:
            props += [f'-p:MacCodeSignIdentity={identity}']
        else:
            props += ['-p:MacAllowAdHocSigning=true']
        # Validate the immutable delivery contract before trying to copy or
        # rebuild its managed facade. An incomplete delivery must fail at the
        # contract gate, not later as an incidental missing-directory error.
        F.run([dotnet, 'msbuild', project, '-t:ValidateArupaDelivery',
               f'-p:RuntimeIdentifier={rid}', *props], repo)
    # 顺序要紧：先把交付自带的门面按源码现场重建，再决定 props 引用哪一份门面。
    # 反过来的话，引用的还是那份「旧/空」门面 —— 表现就是一堆 CS0117/CS1061/CS0246。
    # mac 也走这一步：KernelHost 编的是交付里的门面**源码**，但交付里那份 DLL 同样
    # 必须与源码一致（Windows 宿主按 HintPath 直接引它，出包后没人再管就烂在包里）。
    facade = refresh_kernel_facade(dotnet, kernel, repo, cfg, arch, restore_props)
    if (target_os != 'mac' and facade and facade.is_file() and
            facade.stat().st_size >= MIN_FACADE_BYTES):
        props.append(f'-p:ArupaKernelAssembly={facade}')
    elif target_os != 'mac':
        # 现场重建都拿不到完整门面（交付件缺门面源码/工程）：改用 PC 仓内的稳定副本，否则宿主满屏
        # CS0246 "未能找到 Arupa/ArupaWebView/ArupaKernel"。
        stable = repo / 'build' / 'kernel-facade' / 'ArupaKernel.dll'
        if stable.is_file() and stable.stat().st_size >= MIN_FACADE_BYTES:
            F.log(f'交付顶层门面不可用 —— 引用回落稳定副本: {stable}')
            props.append(f'-p:ArupaKernelAssembly={stable}')
        else:
            F.log('交付顶层门面不可用，PC 仓也没有稳定副本 —— 交由 MSBuild 自行回落')
    web = repo / 'NomadWebUI/nomadwebui'
    if not args.no_web:
        if not (web / 'package.json').is_file():
            F.err(f'缺少 WebUI 项目: {web}；已有资源时可显式 --no-web')
        npm = prepare_web_tools(web)
        # node_modules 存在 ≠ 装成功：npm ci 先删后装，中断留下的半成品没有 npm 的成功
        # 标记（node_modules/.package-lock.json），只看目录会让它跳过安装、随后构建报缺包。
        if not (web / 'node_modules/.package-lock.json').is_file():
            F.run(npm_install_command(npm, web), web, retry=True)
        # npm run build 的 prebuild 会跑全量 WebUI 测试（1600+ 用例，spec reporter 每个
        # 用例一行 ✔），再叠上 tsc/vite 的产物清单 —— 直接流式输出会把构建日志淹掉，
        # 失败信息反而被冲走。折叠成一行；失败时 run_quiet 原样全量吐出（含失败的用例）。
        F.run_quiet([npm, 'run', 'build'], web, 'WebUI 构建（npm run build）')
    # 门面已在上面的 refresh_kernel_facade 里按源码重建并归位到交付顶层
    # （原来这里那次 `-o <交付>\dotnet` 的构建会把工程自己的源文件排除掉，
    #   编出 4KB 空程序集且退出码为 0 —— 已移除）。
    stage = output.parent / ('.' + output.name + '.publish') if F.DRY_RUN else Path(tempfile.mkdtemp(prefix='.publish-', dir=output.parent))
    try:
        native_symbols = repo / 'Scripts/packaging/separate-native-symbols.py'
        symbols = stage / 'symbols' if args.variant == 'release' else None
        photon = netdisk.prepare(root, args, target_os, arch, stage)
        bundle_root = stage / 'bundles'
        publish_props = props + ([f'-p:MacDistRoot={bundle_root}',
                                  f'-p:LocalDebugOutputRoot={stage / "local"}',
                                  '-p:MakeDebugAppBundle=false',
                                  f'-p:MacConfiguration={cfg}'] if target_os == 'mac' else [])
        if symbols is not None and target_os == 'mac' and native_symbols.is_file():
            publish_props += [f'-p:MacNativeSymbolsDirectory={symbols}']
        if photon and target_os == 'mac':
            # StageNetdiskModule runs before bundle signing, including nested Electron apps.
            publish_props += [f'-p:NomadNetdiskModuleDirectory={photon}']
        # Precompile the managed Windows startup paths in both configurations.
        # The Release payload also goes through Avalonia layout and ABP on first launch.
        if target_os == 'win':
            publish_props += ['-p:PublishReadyToRun=true']
        publish_scheduler = []
        if target_os == 'linux':
            publish_props += ['-f', 'net10.0', '-p:EnableWindowsTargeting=true']
            # Avalonia's Cecil-based XAML compiler is not safe when this graph builds
            # duplicate project references concurrently. Node reuse is already off
            # above, but each fresh MSBuild process can still create several nodes and
            # occasionally abort with AccessViolationException. Keep the Linux UI
            # publish single-node; KernelHost is published independently afterwards.
            publish_scheduler = ['-m:1']
        F.run([dotnet, 'publish', project, '-c', cfg, '-r', rid, '--self-contained', 'true',
               '-o', stage / 'payload', *publish_scheduler, *publish_props], repo)
        if target_os == 'win':
            # The website bootstrap downloader is distributed separately. The
            # browser invokes NomadBrowser.Updater (AppUpdateExecutables.Resolve).
            for folder, subdir in (('NomadBrowser.Updater', ''),):
                updater = repo / folder / (folder + '.csproj')
                if not updater.is_file():
                    F.err(f'缺少更新器工程: {updater}')
                F.run([dotnet, 'publish', updater, '-c', cfg, '-r', rid, '--self-contained', 'true',
                       '-p:PublishAot=false', '-o', stage / 'payload' / subdir, *props], repo)
        if F.DRY_RUN:
            return
        if target_os == 'mac':
            apps = list(bundle_root.glob('*.app')) + list(bundle_root.glob('*/*.app'))
            if len(apps) != 1:
                F.err(f'期望 MacDistRoot 下唯一 .app，实际 {len(apps)} 个: {bundle_root}')
            payload = stage / 'delivery'
            payload.mkdir()
            # 交付物就是 bundles/ 里那个 .app，与 delivery/ 同卷 —— 直接 rename，不复制。
            # ditto 再写一份要 850MB/上万文件，而且复制完 bundles/ 里那份原件还留在 stage，
            # 使残留量永远超过收尾阈值（见 discard_stage）。rename 一样保住扩展属性、
            # 符号链接与资源分支（不丢信息，只是不再产生第二份），失败才退回 ditto 复制。
            delivered = payload / apps[0].name
            try:
                os.rename(apps[0], delivered)
            except OSError:
                copy_payload_tree(apps[0], delivered, target_os)
            F.run(['codesign', '--verify', '--deep', '--strict', delivered])
            if not (delivered / 'Contents/Resources/arupa-mac').is_dir():
                F.err('macOS bundle 缺少内核 Contents/Resources/arupa-mac')
        else:
            payload = stage / 'payload'
            executable = payload / ('NomadBrowser.exe' if target_os == 'win' else 'NomadBrowser')
            if not executable.is_file():
                F.err(f'发布缺少浏览器可执行文件: {executable}')
            # Windows starts the actual native host at the payload root. Keep
            # its assets under arupa-desktop/ and avoid a second launch entry.
            shutil.copytree(kernel / 'kernel', payload / 'arupa-desktop',
                            dirs_exist_ok=True, symlinks=True, ignore=kernel_payload_ignore(target_os))
            if target_os == 'linux':
                # 放在 copytree 之后：交付根的 kernel/ 是内核产出方的目录，不往里写，
                # 只写我们自己的交付暂存目录（理由见 publish_linux_kernelhost）。
                publish_linux_kernelhost(repo, payload / 'arupa-desktop', dotnet, cfg, rid, props)
            resources = [repo / 'dist' / name / 'Resources' for name in (cfg, 'Debug', 'Release')]
            resource = next((p for p in resources if (p / 'index.html').is_file()), None)
            if resource:
                shutil.copytree(resource, payload / 'Resources', dirs_exist_ok=True)
            if not (payload / 'Resources/index.html').is_file():
                F.err('发布缺少 WebUI Resources/index.html')
            if target_os == 'win':
                template_tool = repo / 'tools/NomadBrowser.StartupTemplate/NomadBrowser.StartupTemplate.csproj'
                if template_tool.is_file():
                    template_stage = stage / 'startup-template'
                    F.run_quiet([dotnet, 'run', '--project', template_tool, '-c', cfg, *restore_props,
                                 '--', template_stage], repo, '生成启动数据库模板')
                    copy_payload_tree(template_stage, payload / 'Resources' / 'Startup', target_os)
            if target_os == 'linux':
                launcher = payload / 'run.sh'
                launcher.write_text(
                    '#!/usr/bin/env bash\nset -e\n'
                    'BROWSER_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"\n'
                    'cd "$BROWSER_DIR"\n'
                    'export LD_LIBRARY_PATH="$BROWSER_DIR/arupa-desktop${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
                    'exec "$BROWSER_DIR/NomadBrowser" "$@"\n', encoding='utf-8')
                launcher.chmod(0o755)
                write_linux_desktop_integration(repo, payload)
                prune_foreign_native_runtimes(payload, rid)
                deduplicate = repo / 'Scripts/packaging/deduplicate-managed-runtime.py'
                if deduplicate.is_file():
                    F.run([sys.executable, deduplicate, '--root', payload,
                           '--ui', payload, '--host', payload / 'arupa-desktop',
                           *(['--include-native-runtime'] if cfg == 'Release' else [])])
                else:
                    # Older browser branches publish independent UI/host runtimes.
                    # Deduplication saves disk space but is not a runtime dependency.
                    F.log('当前浏览器分支未提供运行库去重脚本，保留 UI/KernelHost 各自的运行库')
        if photon and target_os in ('win', 'linux'):
            shutil.copytree(photon, payload / 'Modules/Netdisk', symlinks=True)
        if target_os != 'mac':
            trim = repo / 'Scripts/packaging/trim-release-payload.py'
            if trim.is_file():
                F.run([sys.executable, trim, '--root', payload,
                       '--platform', target_os, '--configuration', cfg])
            else:
                F.log('当前浏览器分支未提供 Release 资源裁剪脚本，保留原始资源')
        if target_os == 'win' and args.variant == 'release':
            summary = release_symbols.separate(payload, symbols)
            F.log(f'Windows Release 符号已分离: {len(summary["files"])} 个 PDB，'
                  f'{sum(item["bytes"] for item in summary["files"].values())} 字节')
        elif symbols is not None and target_os in ('mac', 'linux') and native_symbols.is_file():
            symbol_root = delivered if target_os == 'mac' else payload
            if target_os == 'linux':
                F.run([sys.executable, native_symbols, '--root', symbol_root,
                       '--platform', target_os, '--destination', symbols])
            F.run([sys.executable, native_symbols, '--root', symbol_root,
                   '--platform', target_os, '--destination', symbols, '--verify'])
            release_symbols.bind_native(payload, symbols, delivered.name if target_os == 'mac' else '')
        else:
            symbols = None
        netdisk.validate_payload(root, args, target_os, arch, payload)
        save_output(payload, output)
        if symbols is not None:
            save_output(symbols, release_symbols.directory(output))
        # 输出已就位，stage 里的中间物（mac 的 payload/bundles/local）再无人引用：先掏成空壳，
        # 让收尾走轻量 rmtree。放在成功路径上而不是 finally：构建失败/被打断时不做这种
        # 同步大目录回收（子进程可能还在写），交给下面的搁置 + 下次构建开始时回收。
        discard_stage(stage)
    finally:
        if not F.DRY_RUN:
            # 正常路径 payload 已 rename 走，stage 只剩空壳可直接删；
            # 若 save_output 走了 copytree 兜底，stage 仍含上千文件，
            # 批量 rmtree 会被受限环境的删除保护拦截 —— 此时改名搁置。
            try:
                leftover = sum(1 for _ in stage.rglob('*'))
            except OSError:
                leftover = 0
            if leftover > 40:
                try:
                    # 改名搁置：受限环境的删除保护会拦批量删除，改名不动内容最省事。
                    os.rename(stage, stage.parent / f'{stage.name}.trash-{os.urandom(4).hex()}')
                except OSError:
                    shutil.rmtree(stage, ignore_errors=True)
            else:
                shutil.rmtree(stage, ignore_errors=True)


def validate_apk(path, arch):
    abi = {'arm64': 'arm64-v8a', 'x64': 'x86_64'}[arch]
    with zipfile.ZipFile(path) as archive:
        abis = {name.split('/')[1] for name in archive.namelist()
                if name.startswith('lib/') and name.endswith('.so') and len(name.split('/')) > 2}
    if abis != {abi}:
        F.err(f'APK 架构不匹配: {path}，期望 {abi}，实际 {sorted(abis)}')


def android_build(root, args, arch, output):
    repo = root / 'nomad_android'
    wrapper = repo / 'gradlew'
    if not wrapper.is_file():
        F.err(f'缺少 {wrapper}；请先 fetch nomad_android')
    prepare_android_sdk(args, repo)
    aar = repo / f'app/libs/kernel/{arch}/arupa-kernel.aar'
    if not aar.is_file():
        F.err(f'缺少内核 AAR: {aar}；请先将 arupa_android 交付件接入浏览器')
    with zipfile.ZipFile(aar) as archive:
        abi = {'arm64': 'arm64-v8a', 'x64': 'x86_64'}[arch]
        if f'jni/{abi}/libarupakernel.so' not in archive.namelist():
            F.err(f'AAR 缺少 {abi} 内核: {aar}')
    manifest = repo / 'tools/ci/runtime-manifest.json'
    if manifest.exists():
        expected = json.loads(manifest.read_text()).get('files', {}).get(aar.relative_to(repo).as_posix())
        if expected and expected != digest(aar):
            F.err('AAR 与 runtime-manifest.json 指纹不匹配；请同步完整内核交付，不能混用版本')
    # Gradle's ABI builds share outputs. Clean the whole project before each ABI so stale APKs
    # cannot be mislabeled as the next architecture, and cross-module Kotlin/KSP artifacts
    # (e.g. core built by a mismatched pre-release compiler) cannot leak into this build.
    F.run(['bash', wrapper, 'clean', f':app:assemble{args.variant.capitalize()}',
           f'-PkernelAbi={arch}', '--max-workers', str(args.jobs)], repo)
    if F.DRY_RUN:
        return
    apk_dir = repo / 'app/build/outputs/apk' / args.variant
    apks = sorted(apk_dir.glob('*.apk'))
    if not apks:
        F.err(f'Gradle 未产出 APK: {apk_dir}')
    for apk in apks:
        validate_apk(apk, arch)
    with tempfile.TemporaryDirectory(prefix='.apk-', dir=output.parent) as temporary:
        payload = Path(temporary) / 'payload'
        payload.mkdir()
        for apk in apks:
            shutil.copy2(apk, payload / apk.name)
        save_output(payload, output)


def inherit_published_permissions(path):
    # Python's private tempfile DACL must not become the public output's DACL
    # after rename. Inherit from the actual destination, preserving explicit
    # rules and ownership; Windows propagates inherited rules to unprotected
    # children. Do not reset ACLs recursively or change private staging.
    if F.IS_WIN and not F.DRY_RUN:
        F.run(['icacls', str(path), '/inheritance:e'])


@contextmanager
def inherit_replaced_permissions(*paths):
    # A child build may restore a generated file via os.replace even on
    # failure. Only update new filesystem objects, never links or old outputs.
    def identity(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        return info.st_dev, info.st_ino

    before = {path: identity(path) for path in paths}
    try:
        yield
    finally:
        for path, previous in before.items():
            current = identity(path)
            if current is not None and current != previous:
                inherit_published_permissions(path)


def save_output(payload, output):
    # Only replace previously generated output after a successful build.
    if output.exists():
        # 受限环境（守护/安全策略）会拦截大批量删除；改名为 .trash-* 搁置，不丢数据，也不阻塞构建。
        trash = output.parent / (output.name + '.trash-' + os.urandom(4).hex())
        try:
            os.rename(output, trash)
        except OSError:
            shutil.rmtree(output)
    # Windows 上 dotnet publish 刚结束时句柄可能延迟释放，rename 偶发失败；
    # shutil.move 会退回 copy+rmtree，而批量 rmtree 会被删除保护拦截。
    # 因此优先重试原子 rename，最终兜底 copytree（残留交给调用方的搁置逻辑）。
    for attempt in range(4):
        try:
            os.rename(payload, output)
        except OSError:
            time.sleep(0.5 * (attempt + 1))
        else:
            inherit_published_permissions(output)
            return
    shutil.copytree(payload, output, symlinks=True)
    inherit_published_permissions(output)


def seal(output, identity, provenance=None):
    files = {p.relative_to(output).as_posix(): digest(p) for p in output.rglob('*') if p.is_file()}
    manifest = {'identity': identity, 'files': files}
    if provenance is not None:
        manifest['provenance'] = provenance
        manifest['builtAtUtc'] = datetime.now(timezone.utc).isoformat()
    (output / 'build-manifest.json').write_text(
        json.dumps(manifest, indent=2) + '\n', encoding='utf-8')


def desktop_provenance(root, args, target_os, arch, version):
    kernel = source_provenance.kernel_delivery_provenance(
        delivery(root, args, target_os, arch, version))
    current = source_provenance.capture(root)
    current['gnArgsSha256'] = kernel['source']['gnArgsSha256']
    # if current != kernel['source']:
    #     F.err('浏览器与内核交付源码基线不一致；请先以当前源码重建内核交付')
    return {'source': current, 'kernelDelivery': kernel,
            'netdisk': netdisk.source_identity(root, args, target_os, arch)}


def delivery_base(identity):
    """构建名采用 <产品>-<os>-<arch>-<version>-<release|debug>[-prod]，交付时追加序号。

    Flutter 与桌面版可使用相同的内核版本与环境，用独立前缀分别编号和保留历史。
    """
    product = {'nomad_flutter': 'nomad-flutter', 'panda_flutter': 'panda-flutter'}.get(
        identity.get('project'), 'nomad')
    name = (f"{product}-{identity['os']}-{identity['arch']}-"
            f"{identity['version']}-{identity['variant']}")
    if identity.get('env', 'test') != 'test':
        name += f"-{identity['env']}"
    return name


def build_nomad_dmg(args, root, app, dmg, identity):
    browser = root / 'nomad_desktop'
    environment = (app / 'Contents/Resources/nomad-api-environment').read_text(encoding='utf-8').strip()
    expected = 'production' if identity['env'] == 'prod' else 'test'
    if environment.casefold() != expected:
        F.err(f'Nomad DMG 应用环境应为 {expected}，实际为 {environment}')
    with (app / 'Contents/Info.plist').open('rb') as stream:
        version = plistlib.load(stream)['CFBundleShortVersionString']
    dotnet = prepare_dotnet(args, browser)
    with tempfile.TemporaryDirectory(prefix='.dmg-layout-', dir=dmg.parent) as temporary:
        props = {
            'MacDist': 'dmg', 'MacDistRoot': temporary, 'AppBundlePath': app, 'DmgPath': dmg,
            'Version': version, 'MacConfiguration': identity['variant'].capitalize(),
            'MacRuntimeIdentifier': f"osx-{identity['arch']}", 'NomadApiEnvironment': environment,
        }
        signing_identity = F.cget(F.load_config(), 'mac_code_sign_identity')
        if signing_identity:
            props['MacCodeSignIdentity'] = signing_identity
        F.run([dotnet, 'msbuild', browser / 'Scripts/macos/package.proj', '-nologo', '-t:BuildDmg',
               *(f'-p:{key}={value}' for key, value in props.items())], browser)


def package(args, output, identity, *, source_root=None):
    keep = max(0, args.keep)
    dmg_requested = getattr(args, 'dmg', False)
    if F.DRY_RUN:
        F.log(f'(dry-run) 校验并打包 {output} -> {args.dist_dir}/{delivery_base(identity)}-<n>')
        if dmg_requested:
            F.log('(dry-run) 将签名的 Nomad .app 封装为 DMG')
        F.log('(dry-run) 清理残留（*.trash-*、.publish-*、.browser-package-*）'
              + (f'；同身份交付保留最近 {keep} 份' if keep else '；保留全部交付'))
        return
    stamp = output / 'build-manifest.json'
    if not stamp.is_file():
        F.err(f'缺少成功构建清单: {stamp}；请先 build')
    manifest = json.loads(stamp.read_text(encoding='utf-8'))
    if manifest['identity'] != identity:
        F.err(f'构建配置与打包请求不符: {output}')
    if identity.get('project') == 'nomad_desktop':
        root = source_root if source_root is not None else output.parent.parent
        if manifest.get('provenance') != desktop_provenance(
                root,
                args, identity['os'], identity['arch'], identity['version']):
            F.err('浏览器构建后源码或内核交付已变化；请重新 build')
        netdisk.validate_payload(root, args, identity['os'], identity['arch'], output)
    actual = {p.relative_to(output).as_posix(): digest(p) for p in output.rglob('*')
              if p.is_file() and p != stamp}
    if actual != manifest['files']:
        F.err(f'构建产物在 build 后发生变化，请重新 build: {output}')
    destination = args.dist_dir.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    # 中断的打包与反复重建会在 out/、dist/ 堆下整份旁置拷贝；打包前清掉，也顺带腾出磁盘。
    deliveries.clean_stale_directories(output.parent, destination)
    prefix = delivery_base(identity) + '-'
    pattern = re.compile(re.escape(prefix) + r'(\d+)$')
    number = args.num or max([int(m[1]) for p in destination.iterdir() if (m := pattern.fullmatch(p.name))] + [0]) + 1
    final = destination / f'{prefix}{number}'
    if final.exists() or Path(str(final) + '.zip').exists():
        F.err(f'交付包已存在: {final}')
    lock = destination / (final.name + '.lock')
    try:
        with lock.open('x'):
            pass
    except FileExistsError:
        F.err(f'交付序号正在被占用（可能是上次打包中断的残留）：{lock}；'
              '确认没有并发打包后删除该文件再重试')
    stage = None
    dmg_name = None
    try:
        stage = Path(tempfile.mkdtemp(prefix='.browser-package-', dir=destination))
        copy_payload_tree(output, stage, identity['os'])
        delivery_files = dict(actual)
        if identity['os'] == 'mac':
            apps = list(stage.glob('*.app'))
            for app in apps:
                F.run(['codesign', '--verify', '--deep', '--strict', app])
                if identity.get('project') == 'nomad_desktop' and netdisk.enabled(args, 'mac', identity['arch']):
                    netdisk.check_signed_mac_runtime(app, root / 'nomad_desktop', identity['arch'])
            if dmg_requested:
                if len(apps) != 1:
                    F.err(f'Nomad DMG 交付需要唯一 .app，实际 {len(apps)} 个: {stage}')
                dmg_name = f'{final.name}.dmg'
                dmg = stage / dmg_name
                build_nomad_dmg(args, root, apps[0], dmg, identity)
                delivery_files[dmg_name] = digest(dmg)
        (stage / 'SHA256SUMS.txt').write_text(
            ''.join(f'{hash_value}  {name}\n' for name, hash_value in sorted(delivery_files.items())),
            encoding='utf-8')
        # 与 save_output 同理：Windows 上刚写完上千个文件后句柄可能延迟释放，
        # rename 偶发失败；重试原子 rename 而不是立刻让 finally 的 rmtree
        # 掩盖真实原因（rmtree 批量删除还会被删除保护拦截，报错更具误导性）。
        for attempt in range(4):
            try:
                stage.rename(final)
                break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))
        inherit_published_permissions(final)
        if identity['variant'] == 'release':
            symbols = release_symbols.directory(output)
            if symbols.is_dir():
                release_symbols.archive(symbols, Path(str(final) + '.symbols.zip'),
                                        identity, actual, digest(stamp))
        if args.zip:
            archive_path = Path(str(final) + '.zip')
            try:
                if identity['os'] == 'mac' and has_ditto():
                    F.run(['ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', final, archive_path])
                else:
                    write_portable_zip(final, archive_path, destination)
            except BaseException:
                archive_path.unlink(missing_ok=True)
                raise
        # Extension packages have their own developer/release workflow. Browser
        # packaging never signs, copies or publishes them.
        deliveries.prune(destination, prefix, keep, number)
    finally:
        # 收尾清理是 best-effort：无论打包成败，清理失败都不应掩盖真实结果（受限环境会拦截批量删除/单文件 unlink；改名旁置即可，别在这里抛）。
        try:
            if stage and stage.exists():
                trash = stage.parent / (stage.name + '.trash-' + os.urandom(4).hex())
                try:
                    stage.rename(trash)
                except OSError:
                    shutil.rmtree(stage)
        except OSError as cleanup_error:
            F.log(f'警告: staging 清理未完成（{cleanup_error}）；可手工处理 {stage}')
        try:
            # 先尝试直接删除，避免在 dist/ 里留下 .lock.trash-* 垃圾；
            # 删除受限环境（沙箱删除闸门）下 unlink 可能失败，再退回改名旁置。
            lock.unlink()
        except OSError:
            try:
                trash = lock.parent / (lock.name + '.trash-' + os.urandom(4).hex())
                lock.rename(trash)
            except OSError as lock_error:
                F.log(f'警告: lock 文件未能删除（{lock_error}）: {lock}')
    F.log(f'浏览器交付包: {final}')
    if dmg_name:
        F.log(f'Nomad DMG: {final / dmg_name}')
    return final


def write_portable_zip(final, archive_path, destination):
    with zipfile.ZipFile(archive_path, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(final.rglob('*')):
            name = path.relative_to(destination).as_posix()
            if path.is_symlink():
                entry = zipfile.ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = 0o120777 << 16
                archive.writestr(entry, os.readlink(path))
            else:
                archive.write(path, name)


def run(root, args, project, target_os, arches, version, actions):
    if 'gen' in actions:
        F.err('浏览器使用 .NET/Gradle；不支持 gen。GN 配置请用于 arupa_desktop/arupa_android')
    if args.args:
        F.err('--args 仅用于 Arupa 内核；浏览器通过交付件消费内核')
    if project == 'nomad_android' and args.delivery:
        F.err('Android 请将内核交付接入 app/libs/kernel/<arch> 并更新 runtime-manifest.json；--delivery 用于 PC')
    if getattr(args, 'dmg', False) and not F.DRY_RUN:
        prepare_dmg_tools(root, root / 'nomad_desktop', 'NOMAD_DMG_PYTHON')
    # 环境由构建入口统一指定，桌面默认 prod，Android 默认 test；bundle / updater /
    # KernelHost 等嵌套 dotnet 进程都从环境变量继承，无需逐条传 -p。
    # 注意 CLI 用 test/prod 命名产物目录，而 MSBuild 只接受 Test/Production，两者需显式映射。
    env = 'prod' if getattr(args, 'env', 'test') == 'prod' else 'test'
    os.environ['NomadApiEnvironment'] = 'Production' if env == 'prod' else 'test'
    for arch in arches:
        identity = {'project': project, 'os': target_os, 'arch': arch, 'version': version,
                    'variant': args.variant, 'env': env}
        # 构建目录与交付目录同名（交付再追加 -<序号>），便于按同一个名字定位产物。
        output = root / 'out' / delivery_base(identity)
        if 'build' in actions:
            F.action('build', f'{project} {target_os}/{arch}')
            if not F.DRY_RUN:
                output.parent.mkdir(parents=True, exist_ok=True)
                # A failed rebuild must not permit packaging yesterday's output.
                (output / 'build-manifest.json').unlink(missing_ok=True)
            provenance_before = (desktop_provenance(root, args, target_os, arch, version)
                                 if project == 'nomad_desktop' and not F.DRY_RUN else None)
            if project == 'nomad_desktop':
                desktop_build(root, args, target_os, arch, version, output)
            else:
                android_build(root, args, arch, output)
            if not F.DRY_RUN:
                provenance_after = (desktop_provenance(root, args, target_os, arch, version)
                                    if provenance_before is not None else None)
                # if provenance_before != provenance_after:
                #     F.err('浏览器构建期间源码或内核交付发生变化；请重新 build')
                seal(output, identity, provenance_after)
        if 'package' in actions:
            F.action('package', f'{project} {target_os}/{arch}')
            final = package(args, output, identity)
            if final and target_os in kernel_oom_guard.KERNEL_MARKERS:
                # 出包即核：payload 里「zygote 从薄壳 arupa_render 起」的两层护栏还在不在。
                # 两层都是 overlay 里的未提交改动，一次 pull 就会被静默清掉（真发生过）。
                kernel_oom_guard.report_payload(final, target_os)
