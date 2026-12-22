"""Build the browser-owned Photon module from a local, isolated source snapshot."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import fetch as F
from apple_tools import xcode_directory


SUPPORTED = {('win', 'x64'), ('mac', 'arm64'), ('mac', 'x64'), ('linux', 'x64')}
PHOTON_SOURCES = {'nomad_desktop': 'photon-desktop-nomad', 'panda_desktop': 'photon-desktop-panda'}
PRODUCTION_LOCAL = '.env.production.local'
PRODUCTION_BUILD_KEYS = ('VITE_AD_APP_KEY', 'MAIN_VITE_CUSTOMER_SECRET')
EXCLUDED_SOURCE = {'.npmrc', PRODUCTION_LOCAL}


def enabled(args, target_os, arch):
    return not getattr(args, 'no_netdisk', False) and (target_os, arch) in SUPPORTED


def source_directory(root, args, browser='nomad_desktop'):
    return Path(getattr(args, 'photon_source', None) or root / PHOTON_SOURCES[browser]).expanduser().resolve()


def source_files(source):
    try:
        result = subprocess.run(['git', '-C', str(source), 'ls-files', '-z'],
                                capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError(f'Photon 源码不是可读取的 Git 工作区: {source}') from error
    names = sorted(n.decode('utf-8') for n in result.stdout.split(b'\0') if n)
    return [name for name in names if name not in EXCLUDED_SOURCE and not name.startswith('.git/')]


def source_identity(root, args, target_os, arch, browser='nomad_desktop'):
    if not enabled(args, target_os, arch):
        return {'enabled': False, 'reason': 'disabled' if getattr(args, 'no_netdisk', False) else 'unsupported-target'}
    environment = 'production' if getattr(args, 'env', 'test') == 'prod' else 'sit'
    if browser == 'panda_desktop' and environment != 'production':
        raise RuntimeError('熊猫网盘只提供生产内嵌构建，请使用 --env prod')
    source = source_directory(root, args, browser)
    if not (source / 'package.json').is_file():
        raise RuntimeError(f'缺少 Photon 源码: {source}；请准备 {PHOTON_SOURCES[browser]}，或使用 --photon-source 指定；纯浏览器构建可显式 --no-netdisk')
    head = subprocess.run(['git', '-C', str(source), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, check=True).stdout.strip()
    digest = hashlib.sha256()
    for name in source_files(source):
        digest.update(name.encode('utf-8') + b'\0')
        path = source / name
        digest.update(path.read_bytes() if path.is_file() else b'<deleted>')
        digest.update(b'\0')
    return {'enabled': True, 'commit': head, 'sourceSha256': digest.hexdigest(),
            'environment': environment,
            'version': json.loads((source / 'package.json').read_text(encoding='utf-8'))['version']}


def child_environment(source, scratch, identity, browser='nomad_desktop'):
    env = {key: value for key, value in os.environ.items()
           if key not in PRODUCTION_BUILD_KEYS
           and not key.startswith(('VITE_', 'PHOTON_INSTALLER_', 'NOMAD_PHOTON_', 'BROWSER_PHOTON_'))
           and key != 'PANDA_BUILD_TARGET'}
    # Never let standalone installer configuration or inherited endpoints change
    # the embedded environment. Keep private registry configuration outside staging.
    env.pop('ELECTRON_RUN_AS_NODE', None)
    env['HUSKY'] = '0'
    env['GIT_CEILING_DIRECTORIES'] = str(scratch)
    # Electron 33 内置的 Node 20 只支持到 Node-API 9；宿主 Node 22 默认会把
    # sqlite3 编成 Node-API 10，打包后的运行时加载会直接段错误。
    env['npm_config_napi_build_version'] = '6'
    product = 'panda-cloud-desktop' if browser == 'panda_desktop' else 'photon-desktop'
    env['VITE_SENTRY_RELEASE'] = f"{product}@{identity['version']}+{identity['commit'][:12]}-embedded-{identity['environment']}-{identity['sourceSha256'][:12]}"
    if (source / '.npmrc').is_file() and browser != 'panda_desktop':
        # The snapshot has no project .npmrc. Layer the user's login below the
        # project settings without copying either file into the build directory.
        user_config = Path(env.pop('npm_config_userconfig', None) or
                           env.get('NPM_CONFIG_USERCONFIG') or Path.home() / '.npmrc').expanduser()
        if user_config.is_file():
            env['NPM_CONFIG_GLOBALCONFIG'] = str(user_config.resolve())
        env['NPM_CONFIG_USERCONFIG'] = str(source / '.npmrc')
    return env


def monitoring_environment(node, source, environment, env):
    if environment != 'production':
        return env

    credentials = {key: os.environ.get(key, '') for key in PRODUCTION_BUILD_KEYS}
    credentials['VITE_AD_APP_KEY'] = credentials['VITE_AD_APP_KEY'].strip()
    local = source / PRODUCTION_LOCAL
    if not all(credentials.values()) and local.is_file():
        # Use the same dotenv parser as Photon. Only return the selected keys,
        # and keep the local file outside the build snapshot.
        result = subprocess.run([node, '-e',
            "const profile = require('node:util').parseEnv(require('node:fs').readFileSync(process.argv[1], 'utf8'));"
            "process.stdout.write(JSON.stringify(Object.fromEntries(process.argv.slice(2).map(key => [key, profile[key]]))));",
            str(local), *PRODUCTION_BUILD_KEYS], env=env, capture_output=True, encoding='utf-8')
        if result.returncode != 0:
            raise RuntimeError(f'无法读取 Photon 生产构建配置 {PRODUCTION_LOCAL}')
        fallback = json.loads(result.stdout)
        credentials['VITE_AD_APP_KEY'] = credentials['VITE_AD_APP_KEY'] or fallback.get('VITE_AD_APP_KEY', '').strip()
        credentials['MAIN_VITE_CUSTOMER_SECRET'] = credentials['MAIN_VITE_CUSTOMER_SECRET'] or fallback.get('MAIN_VITE_CUSTOMER_SECRET', '')

    return {**env, **{key: value for key, value in credentials.items() if value}}


PNPM_FAILURES = {
    'ERR_PNPM_FETCH_401': '仓库未接受登录凭据，请检查 @photon 私有仓库的 npm 登录和用户级 .npmrc',
    'ERR_PNPM_FETCH_403': '仓库拒绝访问，请检查依赖读取权限',
    'ERR_PNPM_EPERM': '文件访问被拒绝，请检查 pnpm 缓存和构建目录权限',
    'ERR_PNPM_EACCES': '文件访问被拒绝，请检查 pnpm 缓存和构建目录权限',
    'ERR_PNPM_OUTDATED_LOCKFILE': 'pnpm-lock.yaml 与 package.json 不一致，请核对 Photon 源码版本',
}


def run(command, cwd, env, label, private=False, fallback_store=None):
    F.log(label)
    if F.DRY_RUN:
        return
    if private:
        result = subprocess.run([str(p) for p in command], cwd=cwd, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if result.returncode:
            # Never echo registry output, URLs or tokens, even on unknown errors.
            match = re.search(rb'\bERR_PNPM_[A-Z0-9_]+\b', result.stdout)
            code = match[0].decode('ascii') if match else ''
            if (fallback_store and code in ('ERR_PNPM_EPERM', 'ERR_PNPM_EACCES')
                    and re.search(rb'[/\\]files[/\\][0-9a-f]{2}[/\\][0-9a-f]{32}', result.stdout)):
                # Only the isolated snapshot is passed here. Keep partial links
                # out of the retry without deleting or modifying the shared store.
                modules = cwd / 'node_modules'
                if modules.exists():
                    modules.rename(cwd.parent / 'photon-failed-node_modules')
                retry_env = {**env, 'NPM_CONFIG_STORE_DIR': str(fallback_store),
                             'NPM_CONFIG_PACKAGE_IMPORT_METHOD': 'copy'}
                return run(command, cwd, retry_env, f'{code}，使用工作区独立缓存重试 Photon 安装', private=True)
            detail = f'{code}，{PNPM_FAILURES[code]}' if code in PNPM_FAILURES else f'退出码 {result.returncode}'
            raise RuntimeError(f'{label}失败（{detail}，凭据相关输出未展示）')
    else:
        subprocess.run([str(p) for p in command], cwd=cwd, env=env, check=True)


def prepare_native_tools(node, target_os, root, cwd, env):
    if target_os == 'mac':
        # xcrun's cached SDK can belong to newer Command Line Tools while the
        # selected compiler belongs to Xcode. Pin both to the same installation.
        env['DEVELOPER_DIR'] = str(xcode_directory(F.load_config()))
        env['SDKROOT'] = subprocess.check_output(
            ['/usr/bin/xcrun', '--sdk', 'macosx', '--show-sdk-path'], env=env, text=True).strip()
        return
    if target_os != 'win':
        return
    # The adapter's Node-API ABI also works in Electron. Cache official Node
    # headers rather than requiring each developer to prepare node.lib by hand.
    info = json.loads(subprocess.check_output([node, '-e',
        "const p=require('node:path');console.log(JSON.stringify({version:process.versions.node,gyp:p.join(p.dirname(process.execPath),'node_modules/npm/node_modules/node-gyp/bin/node-gyp.js')}))"], text=True))
    # Windows normalizes inherited environment keys to uppercase. Remove that
    # entry before passing the selected path to Node to avoid duplicate names.
    inherited_gyp = env.pop('NPM_CONFIG_NODE_GYP', None)
    gyp = env.get('npm_config_node_gyp') or inherited_gyp or info['gyp']
    if not Path(gyp).is_file():
        raise RuntimeError('Photon 原生帧适配器需要 node-gyp，请安装完整 Node.js/npm 或设置 npm_config_node_gyp')
    cache = root / '.tools/photon-node-headers'
    run([node, gyp, 'install', '--ensure', '--target=' + info['version'], '--devdir=' + str(cache)],
        cwd, env, '准备 Photon 原生帧适配器的 Node-API 头文件')
    env['npm_config_node_gyp'] = gyp
    env['NODE_API_INCLUDE_DIR'] = str(cache / info['version'] / 'include/node')


def installed_dependencies_match_lockfile(source):
    lock = source / 'node_modules/.pnpm/lock.yaml'
    return lock.is_file() and lock.read_text(encoding='utf-8') == (source / 'pnpm-lock.yaml').read_text(encoding='utf-8')


def browser_account_origin(browser, environment):
    config = ET.parse(browser / 'Config/RemoteEnvironments.props')
    prefix = 'Browser' if browser.name == 'panda_desktop' else 'Nomad'
    property_name = prefix + ('ProductionDomain' if environment == 'production' else 'TestDomain')
    return config.findtext(f'.//{property_name}', default='').strip()


def pin_embedded_account_profile(snapshot, browser, environment):
    origin = browser_account_origin(browser, environment)
    if not origin:
        raise RuntimeError('浏览器缺少内嵌 Photon 账号 API 配置')
    # Photon pins the account API in both monitoring and Vite from this profile.
    # Keep the standalone profile intact and bind only the embedded snapshot.
    profile = snapshot / f'.env.{environment}'
    contents = profile.read_text(encoding='utf-8')
    key = 'VITE_NOMAD_AUTH_BASE_URL'
    contents = re.sub(rf'(?m)^[ \t]*(?:export[ \t]+)?{key}[ \t]*=.*(?:\n|$)', '', contents)
    profile.write_text(f'{contents.rstrip()}\n{key}={origin}\n', encoding='utf-8')


def reusable_mac_dependencies(source, arch):
    modules = source / 'node_modules'
    expected = 'x86_64' if arch == 'x64' else 'arm64'
    for relative in ('electron/dist/Electron.app/Contents/MacOS/Electron', 'sqlite3/build/Release/node_sqlite3.node'):
        binary = modules / relative
        if not binary.is_file():
            return False
        info = subprocess.run(['lipo', '-archs', str(binary)], capture_output=True, text=True)
        if info.returncode or expected not in info.stdout.split():
            return False
    gyp = modules / 'sqlite3/build/config.gypi'
    if gyp.is_file():
        match = re.search(r'"napi_build_version":\s*"(\d+)"',
                          gyp.read_text(encoding='utf-8', errors='replace'))
        if match and int(match.group(1)) > 9:
            return False
    return True


def prepare(root, args, target_os, arch, scratch, browser='nomad_desktop'):
    if not enabled(args, target_os, arch):
        if not getattr(args, 'no_netdisk', False):
            F.log(f'当前 Photon 嵌入模块不支持 {target_os}/{arch}，按现有浏览器能力构建')
        return None
    source = source_directory(root, args, browser)
    if F.DRY_RUN:
        F.log(f'(dry-run) 隔离构建 Photon {source}，环境 {"production" if args.env == "prod" else "sit"}，组装 Modules/Netdisk（{target_os}/{arch}）')
        return scratch / 'Netdisk'
    identity = source_identity(root, args, target_os, arch, browser)
    browser_root = root / browser
    panda = browser == 'panda_desktop'
    if not (source / 'src/main/embedded/runtime.ts').is_file():
        raise RuntimeError(f'{source} 缺少浏览器嵌入认证，请检查 {PHOTON_SOURCES[browser]} 的嵌入分支')
    if panda and not (source / 'scripts/embedded/build.mjs').is_file():
        raise RuntimeError('熊猫网盘源码缺少生产内嵌构建入口，请使用 feat/browser-embedded 分支')
    node = shutil.which('node')
    if not node or not shutil.which('pnpm'):
        raise RuntimeError('Photon 构建需要 Node.js 22+ 和 pnpm，请先安装构建工具')
    check = subprocess.run([node, '-e', "if(typeof require('node:util').parseEnv!=='function')process.exit(1)"], capture_output=True)
    if check.returncode:
        raise RuntimeError('Photon 构建需要支持 node:util.parseEnv 的 Node.js，请使用 Node.js 22+')
    if target_os == 'mac':
        host = subprocess.check_output([node, '-p', 'process.platform + "/" + process.arch'], text=True).strip()
        if host != 'darwin/' + arch:
            raise RuntimeError(f'Photon 构建和运行校验需要 darwin/{arch} Node.js，当前为 {host}')
    snapshot = scratch / 'photon-source'
    snapshot.mkdir(parents=True)
    for name in source_files(source):
        original = source / name
        if not original.is_file():
            continue
        destination = snapshot / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, destination)
    if panda:
        # Preserve the tracked registry configuration and let pnpm read its usual
        # user-level credentials. The snapshot and its .npmrc stay out of Netdisk.
        npmrc = subprocess.check_output(['git', '-C', str(source), 'show', 'HEAD:.npmrc'])
        (snapshot / '.npmrc').write_bytes(npmrc)
    else:
        pin_embedded_account_profile(snapshot, browser_root, identity['environment'])
    env = child_environment(source, scratch, identity, browser)
    if target_os == 'mac':
        env.update(npm_config_arch=arch, npm_config_platform='darwin')
    same_lock = installed_dependencies_match_lockfile(source)
    if target_os == 'mac' and same_lock and reusable_mac_dependencies(source, arch):
        run(['cp', '-cRP', source / 'node_modules', snapshot / 'node_modules'], snapshot, env,
            f'复制锁文件及架构匹配的 Photon macOS {arch} 依赖到暂存目录')
    elif target_os != 'mac' and same_lock and (source / 'node_modules/electron/package.json').is_file():
        run([node, '-e', "require('node:fs').symlinkSync(process.argv[1],process.argv[2],process.platform==='win32'?'junction':'dir')",
             source / 'node_modules', snapshot / 'node_modules'], snapshot, env, '复用已安装的 Photon 依赖（不改写原构建输出）')
    else:
        run([node, '-e', "const r=require('node:child_process').spawnSync(process.platform==='win32'?'pnpm.cmd':'pnpm',['install','--frozen-lockfile'],{stdio:'inherit',shell:process.platform==='win32'});process.exit(r.status??1)"],
            snapshot, env, '安装锁定的 Photon 构建依赖', private=True,
            fallback_store=root / '.tools/photon-pnpm-store' if target_os == 'win' else None)
    # An interrupted/cleaned dependency install may retain package.json while
    # losing the downloaded Electron runtime. pnpm's lockfile check won't fix it.
    executable = {'mac': 'Electron.app/Contents/MacOS/Electron', 'win': 'electron.exe', 'linux': 'electron'}[target_os]
    if not (snapshot / 'node_modules/electron/dist' / executable).is_file():
        env.pop('ELECTRON_SKIP_BINARY_DOWNLOAD', None)
        run([node, snapshot / 'node_modules/electron/install.js'], snapshot, env,
            '补齐 Electron 运行文件', private=True)
    if not (snapshot / 'node_modules/electron/dist' / executable).is_file():
        raise RuntimeError('Electron 安装未生成目标平台运行文件，请检查下载配置')
    build_env = monitoring_environment(node, source, identity['environment'], env)
    command = [node, snapshot / 'scripts/embedded/build.mjs'] if panda else [
        node, snapshot / 'scripts/build-monitoring.mjs', identity['environment']]
    run(command, snapshot, build_env,
        '构建 Photon 网盘（' + identity['environment'] + '）')
    # Reuse the same staging, authentication and native dependency gates as CI.
    stage = browser_root / 'Scripts/experiments/PhotonPackage/stage-runtime.mjs'
    env['BROWSER_PHOTON_TARGET_ARCH' if panda else 'NOMAD_PHOTON_TARGET_ARCH'] = arch
    if panda:
        env['BROWSER_BRAND'] = 'panda'
    module = scratch / 'Netdisk'
    prepare_native_tools(node, target_os, root, snapshot, env)
    run([node, stage, snapshot, module, '--asar'], browser_root, env, '组装 Photon/Electron/播放器及原生帧适配器')
    if source_identity(root, args, target_os, arch, browser) != identity:
        raise RuntimeError('Photon 源码在构建期间变化，请重新构建')
    (module / 'source-pin.json').write_text(json.dumps(identity, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    validate_module(module, browser_root, target_os, arch, identity['environment'])
    return module


def validate_module(module, browser, target_os, arch, environment):
    """Fail before signing/sealing if a provider, environment or runtime is missing."""
    module = module.resolve()
    metadata = json.loads((module / 'module.json').read_text(encoding='utf-8'))
    platform = {'win': 'win32', 'mac': 'darwin', 'linux': 'linux'}[target_os]
    if (metadata.get('id') != 'photon' or metadata.get('schemaVersion') != 1 or
            metadata.get('authProtocol') != 1 or metadata.get('enabled') is not True or
            metadata.get('platform') != platform or metadata.get('architecture') != arch or
            metadata.get('environment') != environment or metadata.get('businessTokenMode') != 'direct'):
        raise RuntimeError('Photon 模块平台、架构、环境或认证协议不匹配')
    if metadata.get('runtimeLayout') != 'shared-electron-v1' or metadata.get('playerExecutable') != metadata.get('electron'):
        raise RuntimeError('Photon 网盘和播放器必须共用同一 Electron 运行时')
    expected = browser_account_origin(browser, environment)
    if not expected or metadata.get('accountApiOrigin') != expected:
        raise RuntimeError('Photon 账号环境与浏览器不匹配')
    for key in ['electron', 'application', 'workingDirectory', 'adapter', 'playerIcon', 'playerExecutable']:
        relative = metadata.get(key)
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ':' in relative:
            raise RuntimeError('Photon 模块路径无效: ' + key)
        path = module / relative
        if not path.resolve().is_relative_to(module) or not (path.is_dir() if key == 'workingDirectory' else path.is_file()):
            raise RuntimeError('Photon 模块组件缺失或路径越界: ' + key)
    if not (module / 'PhotonAdapter/raw-frames.node').is_file():
        raise RuntimeError('Photon 原生帧适配器缺失')
    components = json.loads((module / 'runtime-components.json').read_text(encoding='utf-8'))
    if not components.get('dependencyCheck') or components.get('runtimeValidation') != 'passed':
        raise RuntimeError('Photon 原生运行依赖尚未通过目标平台验证')
    if target_os == 'mac' and components.get('nativeFrameValidation') != 'passed':
        raise RuntimeError('Photon 原生帧适配器尚未通过随包 Electron 运行验证')
    if any(p.name.lower() in EXCLUDED_SOURCE | {'.env', '.env.local'} for p in module.rglob('*') if p.is_file()):
        raise RuntimeError('Photon 交付目录混入构建凭据文件')
    return metadata


def mac_module(app, browser='nomad_desktop'):
    """定位 macOS App 内的网盘模块根。

    签名会把 Contents/Resources/Modules/Netdisk 移进标准嵌套代码槽
    Contents/PlugIns/<产品网盘>.bundle/Contents/Resources；旧布局仍保留在原路径。
    """
    bundle = 'PandaNetdisk.bundle' if browser == 'panda_desktop' else 'NomadNetdisk.bundle'
    provider = app / 'Contents/PlugIns' / bundle / 'Contents/Resources'
    return provider if provider.is_dir() else app / 'Contents/Resources/Modules/Netdisk'


def validate_payload(root, args, target_os, arch, output, browser='nomad_desktop'):
    if not enabled(args, target_os, arch):
        return
    if target_os == 'mac':
        apps = list(output.glob('*.app'))
        if len(apps) != 1:
            raise RuntimeError('Photon 交付要求唯一 macOS App')
        module = mac_module(apps[0], browser)
    else:
        module = output / 'Modules/Netdisk'
    identity = source_identity(root, args, target_os, arch, browser)
    validate_module(module, root / browser, target_os, arch, identity['environment'])
    if json.loads((module / 'source-pin.json').read_text(encoding='utf-8')) != identity:
        raise RuntimeError('Photon 交付与当前源码不一致，请重新 build')


def check_signed_mac_runtime(app, repo, arch, browser='nomad_desktop'):
    module = mac_module(app, browser)
    metadata = json.loads((module / 'module.json').read_text(encoding='utf-8'))
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'TMPDIR') if key in os.environ}
    env['ELECTRON_RUN_AS_NODE'] = '1'
    project, success = (('Browser.Avalonia', 'browser-netdisk-component-health:ok')
                        if browser == 'panda_desktop' else
                        ('NomadBrowser.Avalonia', 'nomad-netdisk-component-health:ok'))
    probe = subprocess.run([str(module / metadata['electron']),
                            str(repo / project / 'UpdateHealth/NetdiskHealthProbe.cjs'),
                            str(module / metadata['application']), str(module / 'PhotonAdapter/raw-frames.node')],
                           cwd=module / metadata['workingDirectory'], env=env, capture_output=True, text=True, timeout=60)
    if probe.returncode or probe.stdout.strip() != success:
        raise RuntimeError(f'签名后的 Photon {arch} 未通过 SQLite 和原生帧健康检查（exit {probe.returncode}）')
    F.log(f'签名后的 Photon 组件健康检查通过 (darwin/{arch})')


def main():
    parser = argparse.ArgumentParser(description='在当前平台组装浏览器内嵌网盘模块')
    parser.add_argument('browser', choices=PHOTON_SOURCES)
    parser.add_argument('output', type=Path, help='新建的 Netdisk 模块输出目录')
    parser.add_argument('--env', choices=('test', 'prod'), default='prod')
    parser.add_argument('--photon-source', type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error(f'输出目录已存在: {output}')
    node = shutil.which('node')
    if not node:
        parser.error('需要 Node.js 22+ 和 pnpm')
    arch = subprocess.check_output([node, '-p', 'process.arch'], text=True).strip()
    if (F.HOST_OS, arch) not in SUPPORTED:
        parser.error(f'不支持内嵌网盘构建目标 {F.HOST_OS}/{arch}')
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix='netdisk-', dir=output.parent) as work:
            prepare(Path(__file__).resolve().parents[1], args, F.HOST_OS, arch, Path(work),
                    args.browser).rename(output)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')
    print(output)


if __name__ == '__main__':
    main()
