"""Prepare the embedded netdisk and run Panda's macOS Release packager."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from apple_tools import prepare_mac_toolchain
from deliveries import newest_number
import fetch as F
from macos_dmg import prepare_dmg_tools
import netdisk
from nomad import mac_sdk_root, npm_install_command, prepare_dotnet, prepare_web_tools
from panda import delivery_base


ROOT = Path(__file__).resolve().parents[1]


def newest_local_delivery(arch):
    """本地 dist/ 里最新的同架构内核交付（先比版本，再比序号）。"""
    pattern = re.compile(rf'arupa-mac-{re.escape(arch)}-(\d+(?:\.\d+){{3}})-static-(\d+)$')
    best = None
    for path in (ROOT / 'dist').glob(f'arupa-mac-{arch}-*-static-*'):
        matched = pattern.fullmatch(path.name)
        if not matched or not path.is_dir():
            continue
        key = (tuple(int(part) for part in matched[1].split('.')), int(matched[2]))
        if best is None or key > best[0]:
            best = (key, path)
    return best[1] if best else None


def verify_panda_sdk(browser, packager, arch):
    override = os.environ.get('BROWSER_ARUPA_DELIVERY_ROOT')
    if override:
        os.environ['BROWSER_ARUPA_DELIVERY_ROOT'] = str(Path(override).expanduser().resolve())
    plan = json.loads(subprocess.check_output([*packager, '--plan'], cwd=browser, text=True))
    sdk = plan['resources']['kernelDirectory']
    if (not sdk or not Path(sdk).is_dir()) and not override:
        # Config/Kernel.props 的 pin 是给 CI 核对分发目录用的；本地腾磁盘时常整份删掉交付目录
        # （每个近 800MB），只剩 zip。这里退回最新的本地交付，避免打包被已不存在的路径卡住。
        fallback = newest_local_delivery(arch)
        if fallback is not None:
            F.log(f'内核 pin 路径不存在，改用最新的本地交付: {fallback}')
            os.environ['BROWSER_ARUPA_DELIVERY_ROOT'] = str(fallback)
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
    version = (Path(runtime) / '.arupa-version').read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'\d+(?:\.\d+){3}', version):
        F.err(f'Panda SDK 内核版本无效: {Path(runtime) / ".arupa-version"}')
    os.environ['BROWSER_ARUPA_DELIVERY_ROOT'] = sdk
    F.log(f'Panda Arupa SDK: {sdk}（internal_scheme.v1=1）')
    return version


def package_delivery(packager, browser, module, destination, arch, version, *, environment):
    identity = dict(os='mac', arch=arch, version=version, variant='release', env=environment)
    prefix = delivery_base(identity) + '-'
    destination.mkdir(parents=True, exist_ok=True)
    command = list(packager)
    if module is not None:
        command.extend(['--netdisk-module', module])
    with tempfile.TemporaryDirectory(prefix='.panda-package-', dir=destination) as staging:
        F.run([*command, '--output-directory', staging], browser)
        sequence = newest_number(destination, prefix) + 1
        output = destination / f'{prefix}{sequence}'
        (Path(staging) / 'panda').rename(output)
    F.log(f'浏览器交付包: {output}')
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env', choices=('test', 'prod'), default='prod', help='目标后端环境，默认为 prod')
    parser.add_argument('--dmg', action='store_true', help='交付 DMG，默认交付签名的 .app')
    options = parser.parse_args()
    arch = {'arm64': 'arm64', 'x86_64': 'x64'}.get(platform.machine())
    if sys.platform != 'darwin' or not arch:
        F.err('bash start.sh panda 使用 macOS 打包器，请在 macOS ARM64 或 Intel 上运行')
    browser = ROOT / 'panda_desktop'
    packager_path = browser / 'Scripts/macos/package.py'
    if not packager_path.is_file():
        F.err(f'缺少 Panda 打包入口: {packager_path}')
    api_environment = 'Production' if options.env == 'prod' else 'Test'
    packager = [sys.executable, packager_path, arch, api_environment]
    if not options.dmg:
        packager.append('--app')
    os.environ['BROWSER_BRAND'] = 'panda'
    os.environ['VITE_BRAND'] = 'panda'
    version = verify_panda_sdk(browser, packager, arch)

    prepare_mac_toolchain(F.load_config())
    sdk_root = mac_sdk_root(os.environ.get('DEVELOPER_DIR'))
    if sdk_root:
        os.environ['SDKROOT'] = sdk_root
    os.environ.setdefault('MSBUILDDISABLENODEREUSE', '1')
    os.environ.setdefault('DOTNET_CLI_USE_MSBUILD_SERVER', '0')
    args = SimpleNamespace(dotnet=None, env=options.env)
    prepare_dotnet(args, browser, browser / 'Browser.Avalonia.Mac/Browser.Avalonia.Mac.csproj')
    web = browser / 'BrowserWebUI/browserwebui'
    npm = prepare_web_tools(web)
    os.environ['BROWSER_NODE_EXECUTABLE'] = str(Path(npm).with_name('node'))
    if options.dmg:
        prepare_dmg_tools(ROOT, browser, 'BROWSER_DMG_PYTHON')
    if not (web / 'node_modules/.package-lock.json').is_file():
        F.run(npm_install_command(npm, web), web, retry=True)

    F.action('build + package', f'Panda macOS/{arch} Release {api_environment}')
    if options.env == 'prod':
        with tempfile.TemporaryDirectory(prefix='panda-package-', dir=ROOT / 'out') as temporary:
            module = netdisk.prepare(ROOT, args, 'mac', arch, Path(temporary), 'panda_desktop')
            package_delivery(packager, browser, module, ROOT / 'dist', arch, version, environment=options.env)
    else:
        package_delivery(packager, browser, None, ROOT / 'dist', arch, version, environment=options.env)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f'[ERROR] {error}')
