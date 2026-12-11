"""Prepare the embedded netdisk and run Panda's macOS Release packager."""
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from apple_tools import prepare_mac_toolchain
import fetch as F
import netdisk
from nomad import mac_sdk_root, npm_install_command, prepare_dotnet, prepare_web_tools


ROOT = Path(__file__).resolve().parents[1]


def prepare_dmg_tools(browser):
    scripts = browser / 'Scripts/macos'
    check = ['bash', str(scripts / 'mac-dmg.sh'), 'check']
    if os.environ.get('BROWSER_DMG_PYTHON'):
        F.run(check, browser)
        return

    requirements = scripts / 'mac-dmg-requirements.txt'
    cache = ROOT / '.tools/panda/dmg-tools' / f'py310plus-{sha256(requirements.read_bytes()).hexdigest()}'
    for python in (browser / 'dist/macos/dmg-tools/bin/python3', cache / 'bin/python3'):
        if python.is_file() and subprocess.run(check, cwd=browser, env={**os.environ, 'BROWSER_DMG_PYTHON': str(python)},
                                              capture_output=True).returncode == 0:
            os.environ['BROWSER_DMG_PYTHON'] = str(python)
            return

    candidates = [sys.executable]
    for version in ('3.12', '3.13', '3.11', '3.10', '3.14'):
        name = f'python{version}'
        candidates.append(shutil.which(name) or str(Path.home() / '.local/bin' / name))
    for executable in candidates:
        if Path(executable).is_file() and subprocess.run([executable, '-c',
                'import sys; sys.exit(sys.version_info < (3, 10))']).returncode == 0:
            F.run([executable, '-m', 'venv', cache])
            python = cache / 'bin/python3'
            F.run([python, '-m', 'pip', 'install', '--disable-pip-version-check', '-r', requirements])
            os.environ['BROWSER_DMG_PYTHON'] = str(python)
            F.run(check, browser)
            return
    F.err('Panda DMG 工具需要 Python 3.10+，也可通过 BROWSER_DMG_PYTHON 选择已准备的环境')


def verify_panda_sdk(browser, packager, arch):
    override = os.environ.get('BROWSER_ARUPA_DELIVERY_ROOT')
    if override:
        os.environ['BROWSER_ARUPA_DELIVERY_ROOT'] = str(Path(override).expanduser().resolve())
    plan = json.loads(subprocess.check_output([*packager, '--plan'], cwd=browser, text=True))
    sdk = plan['resources']['kernelDirectory']
    if not sdk or not Path(sdk).is_dir():
        F.err(f'找不到 Panda 的 macOS {arch} Arupa SDK: {sdk}；可通过 BROWSER_ARUPA_DELIVERY_ROOT 选择完整交付目录')
    resolver = browser / 'Scripts/lib/repository_config.py'
    runtime = subprocess.check_output([sys.executable, resolver, 'kernel', '--platform', 'macos',
        '--architecture', arch, '--sdk-directory', sdk, '--field', 'runtimeDirectory'], text=True).strip()
    library = Path(runtime) / 'libarupa_kernel.dylib'
    result = subprocess.run([sys.executable, '-c',
        "import ctypes,sys; supports=ctypes.CDLL(sys.argv[1]).arupa_kernel_supports; "
        "supports.argtypes=[ctypes.c_char_p]; supports.restype=ctypes.c_int; "
        "sys.exit(0 if supports(b'internal_scheme.v1') == 1 else 1)", library], capture_output=True, text=True)
    if result.returncode:
        F.err(f'Panda 内核预检失败，未能确认 internal_scheme.v1: {library}；请选择支持 Panda 的完整 Arupa SDK')
    os.environ['BROWSER_ARUPA_DELIVERY_ROOT'] = sdk
    F.log(f'Panda Arupa SDK: {sdk}（internal_scheme.v1=1）')


def main():
    arch = {'arm64': 'arm64', 'x86_64': 'x64'}.get(platform.machine())
    if sys.platform != 'darwin' or not arch:
        F.err('bash start.sh panda 使用 macOS DMG 打包器，请在 macOS ARM64 或 Intel 上运行')
    browser = ROOT / 'panda_desktop'
    packager_path = browser / 'Scripts/macos/package.py'
    if not packager_path.is_file():
        F.err(f'缺少 Panda 打包入口: {packager_path}')
    packager = [sys.executable, packager_path, arch, 'Production']
    os.environ['BROWSER_BRAND'] = 'panda'
    os.environ['VITE_BRAND'] = 'panda'
    verify_panda_sdk(browser, packager, arch)

    prepare_mac_toolchain(F.load_config())
    sdk_root = mac_sdk_root(os.environ.get('DEVELOPER_DIR'))
    if sdk_root:
        os.environ['SDKROOT'] = sdk_root
    os.environ.setdefault('MSBUILDDISABLENODEREUSE', '1')
    os.environ.setdefault('DOTNET_CLI_USE_MSBUILD_SERVER', '0')
    args = SimpleNamespace(dotnet=None, env='prod')
    prepare_dotnet(args, browser, browser / 'Browser.Avalonia.Mac/Browser.Avalonia.Mac.csproj')
    web = browser / 'BrowserWebUI/browserwebui'
    npm = prepare_web_tools(web)
    os.environ['BROWSER_NODE_EXECUTABLE'] = str(Path(npm).with_name('node'))
    prepare_dmg_tools(browser)
    if not (web / 'node_modules/.package-lock.json').is_file():
        F.run(npm_install_command(npm, web), web, retry=True)

    output = ROOT / 'dist' / f'panda-mac-{arch}-release-prod' / datetime.now().strftime('%Y%m%d-%H%M%S')
    F.action('build + package', f'Panda macOS/{arch} Release Production')
    with tempfile.TemporaryDirectory(prefix='panda-package-', dir=ROOT / 'out') as temporary:
        module = netdisk.prepare(ROOT, args, 'mac', arch, Path(temporary), 'panda_desktop')
        F.run([*packager, '--netdisk-module', module, '--output-directory', output], browser)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f'[ERROR] {error}')
