#!/usr/bin/env python3
"""Build and package Arupa kernels and Nomad browsers without fetching sources."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

import deliveries
import fetch as F
import kernel_oom_guard
import kernel_src_patches
import native_tools
import publish
import source_provenance
from linux_shared_library import prepare_v8_tls
from concurrency import automatic_jobs
from apple_tools import prepare_mac_toolchain
from platforms import MATRIX, normalize_os, architectures, host_for

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
ALIASES = {"desktop": "arupa_desktop", "android": "arupa_android", "panda": "panda_desktop"}
# 动作的真实执行次序（actions 本身是集合，日志里要靠这个顺序才读得出计划）。
ACTIONS_ORDER = ("gen", "build", "package", "publish")



class BuildArgumentParser(argparse.ArgumentParser):
    def parse_args(self, args=None, namespace=None):
        # Direct callers of build_parser() need the same defaults as main().
        parsed = super().parse_args(args, namespace)
        if parsed.variant is None:
            local_mac = parsed.project in ("nomad_flutter", "panda_flutter") and (parsed.os or F.HOST_OS) == "mac"
            parsed.variant = "debug" if local_mac else "release"
        return parsed


def build_parser():
    p = BuildArgumentParser(description=__doc__)
    p.add_argument("project", choices=("arupa_desktop", "arupa_android", "nomad_desktop", "nomad_flutter", "nomad_android", "panda_desktop", "panda_flutter", *ALIASES))
    p.add_argument("actions", nargs="*", help="gen / build / package / publish / all（默认 all；浏览器仅 build + package；publish 仅内核）")
    p.add_argument("--os", type=normalize_os, choices=tuple(MATRIX), default="")
    p.add_argument("--args", type=Path, help="build 目录内的 GN 配置；默认 build/<os>/args.gn")
    p.add_argument("--arch", choices=("x86", "x64", "arm64", "all"), default="", help="默认：桌面为当前芯片，arupa_android 为 all，Android 浏览器为 arm64")
    p.add_argument("--delivery", type=Path, help="PC 浏览器使用的桌面内核交付包")
    p.add_argument("--sync-sdk", action="store_true", help="nomad_flutter / panda_flutter 从 dist 校验最新匹配交付并更新本机目标的 SDK 锁")
    p.add_argument("--pc-project", type=Path, help="PC 浏览器主 csproj；默认按系统定位")
    p.add_argument("--variant", choices=("debug", "release"), help="浏览器构建配置（Flutter macOS 默认 debug，其余默认 release）")
    p.add_argument("--env", choices=("test", "prod"), default=None,
                   help="浏览器后端环境：nomad_flutter 和 Android 默认 test，其他桌面浏览器默认 prod；生产包目录加 -prod 后缀")
    p.add_argument("--no-web", action="store_true", help="PC 浏览器复用已有 WebUI 资源")
    p.add_argument("--photon-source", type=Path, help="网盘源码目录；默认按产品选择 photon-desktop-nomad 或 photon-desktop-panda")
    p.add_argument("--no-netdisk", action="store_true", help="构建不含网盘的浏览器；Panda 测试包自动跳过网盘")
    p.add_argument("-y", "--yes", action="store_true", help="发现其它编译进程时自动关闭而不逐一确认")
    p.add_argument("--dotnet", help="PC 浏览器的 dotnet 可执行文件；默认 dotnet_path 配置或 PATH")
    p.add_argument("--nuget-config", type=Path, help="PC 构建使用的 NuGet 配置；默认 build/nuget.config（官方 v3 源）")
    p.add_argument("--android-sdk", type=Path, help="Android 浏览器 SDK 目录；也可设置 ANDROID_HOME")
    p.add_argument("--ver", default="", help="内核版本；默认读取 src/chrome/VERSION，编译内核时必须与源码一致")
    p.add_argument("--link", "--mode", choices=("static", "dynamic"), default="static")
    p.add_argument("--jobs", "-j", type=int, default=None, help="并发任务数；Ninja 默认按 CPU/内存自动计算；显式指定可覆盖")
    p.add_argument("--zip", action="store_true", help="打包时额外生成 zip")
    p.add_argument("--dmg", action="store_true", help="macOS 打包时额外生成 DMG")
    p.add_argument("--num", type=int, default=None, help="交付序号（默认自动递增）")
    p.add_argument("--keep", type=int, default=2, help="package保留的交付份数，默认 2（含本次），0 = 保留全部、只清残留")
    p.add_argument("--dist-dir", type=Path, default=ROOT / "dist")
    p.add_argument("--dry-run", action="store_true", help="仅打印计划；允许在任意宿主预览平台矩阵")
    p.add_argument("--url", default="", help="publish 发布站点源，如 http://192.168.77.104:8080；默认取 .env 的 publish_url")
    p.add_argument("--token", default="", help="publish 上传令牌；默认取环境变量/.env 的 publish_upload_token")
    p.add_argument("--allow-http", action="store_true", help="publish 对公网/域名也允许 http://（内网私有地址已默认放行）")
    p.add_argument("--replace", action="store_true", help="publish 强制替换同名交付包（服务端默认对同名已发布包返回 409 拒绝）")
    p.add_argument("--platform", default="", help="publish 元数据 platform；默认按交付包文件名推断（mac / win / linux / android）")
    p.add_argument("--file", default="", help="publish 指定交付包：路径，或直接给交付序号 n；默认取最大的 zip")
    return p


V8_SNAPSHOT_TARGET = "tools/v8_context_snapshot:generate_v8_context_snapshot"

# 会与本次构建抢内存/CPU 的编译相关进程命令行关键字。命中即视为"另一场编译"，
# 需要用户确认后才继续，避免两场 ninja/clang 同时跑导致 OOM（本机 24 核已实测爆过）。
_COMPILER_PROCS = (
    "/ninja",             # ninja 构建驱动（单文件路径，含 windows 的分隔符变体）
    "ninja -C",           # 显式 -C 形式的 ninja
    "clang++",            # clang++ 编译驱动
    "clang ",             # clang 编译驱动（尾随空格，排除 clangd/clang-tidy/clang-format）
    "-cc1",               # clang 实际编译前端 cc1/cc1plus
    "gn gen",             # gn 生成（通常瞬时，命中概率低）
    "autoninja",          # 封装 ninja 的脚本
)

# 进程名黑名单广泛用法：任何包含以上关键词的命令行都算编译进程。
def _suspicious_cmdline(cmdline):
    if not cmdline:
        return False
    joined = " ".join(str(part) for part in cmdline)
    for key in _COMPILER_PROCS:
        if key in joined:
            return True
    return False


def _find_active_builds():
    """返回当前正在运行的其它编译进程 (pid, 命令行) 列表。排除自身进程树。"""
    self_pid = os.getpid()
    my_tree = {self_pid}
    try:
        # 向上收集祖先，向下收集后代，完整隔离本次调用的整个进程树。
        import psutil
        proc = psutil.Process(self_pid)
        my_tree.update(p.pid for p in proc.children(recursive=True))
        ancestor = proc
        while True:
            ppid = ancestor.ppid()
            if ppid in (0, None) or ppid == ancestor.pid:
                break
            my_tree.add(ppid)
            try:
                ancestor = psutil.Process(ppid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                break
        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                if p.info["pid"] in my_tree:
                    continue
                if _suspicious_cmdline(p.info["cmdline"]):
                    yield (p.info["pid"], " ".join(str(x) for x in p.info["cmdline"]))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return
    except ImportError:
        pass  # 无 psutil：退回平台命令
    import subprocess
    try:
        if F.HOST_OS == "win":
            lines = subprocess.run(
                ["wmic", "process", "get", "processid,commandline", "/format:csv"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                check=False, timeout=15).stdout.splitlines()
            for line in lines:
                line = line.strip()
                if not line or "," not in line:
                    continue
                cmdline = line.split(",", 1)[1]
                pid = line.split(",", 1)[0]
                if pid and pid.isdigit() and _suspicious_cmdline([cmdline]):
                    if int(pid) != self_pid:
                        yield (int(pid), cmdline)
        else:
            out = subprocess.run(
                ["ps", "-eo", "pid=,args="], capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False, timeout=15).stdout
            for line in out.splitlines():
                line = line.rstrip("\n")
                if not line:
                    continue
                pid_s, _, rest = line.strip().partition(" ")
                if not pid_s.isdigit() or int(pid_s) == self_pid:
                    continue
                if _suspicious_cmdline([rest]):
                    yield (int(pid_s), rest)
    except (OSError, ValueError):
        return


def _confirm_abort_active_builds(args, actions):
    """编译前检测：若存在其它编译进程则询问用户，返回是否继续。

    无其它编译进程 -> 直接 True；有 -> 交互确认（-y 自动通过），用户拒绝则中止。
    """
    if args.dry_run or "build" not in actions:
        return True
    if F.HOST_OS == "win":
        # 确保 psutil/wmic 在 Windows 可用；都不行就跳过检测（宁可不打断也不能误杀）。
        pass
    active = list(_find_active_builds())
    if not active:
        return True
    F.log(f"检测到 {(len(active))} 个正在运行的编译/构建进程，可能与本次构建冲突:")
    for pid, cmd in active:
        print(f"  pid {pid}: {cmd}")
    if args.yes:
        F.log("-y: 忽略提示，继续当前编译")
        return True
    try:
        answer = input("是否关闭以上进程后再编译？[y/N] 输入 y 关闭，直接回车或 N 中止本次编译: ").strip().lower()
    except EOFError:
        answer = "n"
    if answer not in ("y", "yes"):
        F.log("保留其它编译进程，中止本次编译")
        return False
    # 用户确认关闭：先终止其它编译进程再继续。
    import signal
    for pid, _ in active:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    import time
    time.sleep(1)
    return True


def target_in_graph(out, target):
    """按 build.ninja 判断 ninja 目标是否在构建图里（GN 把标签里的 ':' 转义成 '$:'）。"""
    graph = out / "build.ninja"
    if not graph.is_file():
        return False
    return target.replace(":", "$:") in graph.read_text(encoding="utf-8", errors="replace")


def build_targets(project, target_os, arch, out):
    base = f"//chrome/browser/{project}"
    if project == "arupa_android":
        targets = [base + "/aar:arupa_kernel_aar", "//content/shell:pak"]
        # arm64 交付件必须带 v8_context_snapshot_64.bin：内核 .so 编译期带
        # USE_V8_CONTEXT_SNAPSHOT=true，运行期 gin 按名字在 assets 里找这个文件，缺了直接
        # FATAL（2026-09-28 事故）。该 action 只有被点名才会产出，所以显式加进 ninja 目标；
        # x64 上 use_v8_context_snapshot=false，目标不在图里，也不能传。
        if arch == "arm64":
            if target_in_graph(out, V8_SNAPSHOT_TARGET):
                targets.append(V8_SNAPSHOT_TARGET)
            else:
                F.log(f"注意：构建图里没有 {V8_SNAPSHOT_TARGET}（use_v8_context_snapshot 未生效），"
                      "交付件会缺少 v8_context_snapshot_64.bin")
        return targets
    targets = [base + ":arupa_kernel", "//content/shell:pak",
               "//third_party/hyphenation-patterns:bundle_hyphen_data"]
    if target_os in ("win", "mac", "linux"):
        targets += [base + ":render", base + "/plugin/host:arupa_plugin_host"]
    if target_os == "win":
        targets.append(base + ":kernel_host")
    if target_os == "linux":
        # Ubuntu 24.04 commonly restricts unprivileged user namespaces through
        # AppArmor.  Keep Chromium's SUID sandbox helper in every Linux build so
        # the installer can provision the supported root:root/4755 fallback.
        targets.append("//sandbox/linux:chrome_sandbox")
    return targets


def verify_deps(version):
    """gn gen 前提示未同步的 DEPS 子仓库。

    未同步的独立仓库会让 GN 报 `Unable to load "//third_party/skia/gn/shared_sources.gni"`，
    看到的是"少了个文件"，看不到"DEPS 没同步完"这个真实原因；`fetch deps` 会按同一份清单
    （.gclient_entries）自动补拉这些空仓库。这里只警告、不拦截：有些依赖（ANGLE/Dawn 的测试
    数据）跟本次目标无关，不该因为它们挡住编译；真缺东西时 gn gen 会失败，由 gn_failure_hint
    精确指出是哪个依赖。"""
    broken = F.unsynced_deps()
    if broken is None:
        F.err(f"找不到 {F.WORKSPACE_ROOT / '.gclient_entries'}：DEPS 从未同步；"
              f"请先运行: bash fetch.sh deps --ver {version}")
    if not broken:
        return
    listing = "\n".join(f"  {relative}（应为 {url}）" for relative, url in broken[:10])
    if len(broken) > 10:
        listing += f"\n  …另有 {len(broken) - 10} 个"
    F.log(f"警告: {len(broken)} 个 DEPS 仓库没有同步完成（独立 git 仓库为空）:\n" + listing
          + f"\n若 gn gen 因缺文件失败，请先运行: bash fetch.sh deps --ver {version}")


def repository_path(path):
    """把 GN 报的路径归一成 src 下的相对路径。

    GN 报 `Unable to load "..."` 时给的是绝对路径（/…/src/third_party/skia/gn/x.gni），
    而 import 语句里是 `//third_party/skia/gn/x.gni`，两种都可能出现在输出里。"""
    text = path.replace("\\", "/")
    if text.startswith("//"):
        return text[2:]
    source = SRC.as_posix().rstrip("/")
    if text.startswith(source + "/"):
        return text[len(source) + 1:]
    return text.lstrip("./")


def gn_failure_hint(output, version):
    """把 GN 的 `Unable to load "…"` 翻译成「哪个 DEPS 仓库没同步」+ 修复命令。

    认不出来（GN 本身的配置错误等）就返回 None，让调用方原样抛出错误，不要掩盖真实信息。"""
    if not output:
        return None
    missing = sorted({repository_path(path) for path in re.findall(r'Unable to load "([^"]+)"', output)})
    if not missing:
        return None
    owners = {}
    for relative, url, revision in (F.deps_entries() or []):
        prefix = relative.removeprefix("src/").rstrip("/")
        if prefix:
            owners[prefix] = (relative, f"{url}@{revision}" if revision else url)
    lines, matched = [], False
    for path in missing:
        best = max((prefix for prefix in owners
                    if path == prefix or path.startswith(prefix + "/")), key=len, default=None)
        matched = matched or best is not None
        lines.append(f"  //{path}" + (f"  ← {owners[best][0]}（应为 {owners[best][1]}）" if best else ""))
    head = "GN 生成失败：缺少以下 DEPS 依赖（独立 git 仓库为空）:" if matched else "GN 生成失败：缺少以下文件:"
    return (head + "\n" + "\n".join(lines[:10])
            + f"\n请运行: bash fetch.sh deps --ver {version}（按 .gclient_entries 自动补拉空仓库）")


def args_template(target_os, explicit=None):
    path = (explicit.expanduser() if explicit else ROOT / "build" / target_os / "args.gn").resolve()
    directory = (ROOT / "build").resolve()
    if directory not in path.parents or not path.is_file():
        F.err(f"--args 必须指定 build 目录内已有的 GN 配置文件: {path}")
    return path


def render_args(path, target_os, arch, link):
    if target_os == "android" and link != "static":
        F.err("Android 仅支持 static，不能生成动态构建配置")
    text = path.read_text(encoding="utf-8-sig")
    configured_os = re.findall(r'^[ \t]*target_os[ \t]*=[ \t]*"([^"\n]+)"', text, re.M)
    if configured_os != [target_os]:
        F.err(f"{path} 必须包含唯一的 target_os = \"{target_os}\"，与目标系统一致")
    settings = {"target_cpu": json.dumps(arch),
                "is_component_build": "true" if link == "dynamic" else "false",
                "use_siso": "false", "use_remoteexec": "false"}
    if target_os == "android":
        settings["include_both_v8_snapshots"] = "true" if arch == "arm64" else "false"
        # 与交付口径一致：只有 arm64 用 v8 上下文快照；其余 ABI 必须显式 false，
        # 否则 args.gn 里残留的 true 会让 x64 也编出 v8_context_snapshot_64.bin 被打进交付。
        # 注意：**不要**动 use_v8_context_snapshot_android_secondary_abi —— 64 位图上
        # android_app_secondary_abi 有定义，gin 的 v8_snapshot_secondary_abi_assets 会因此
        # 去要 32 位那份 v8_context_snapshot_32.bin，而本图的 root-target 闭包里没有二级
        # ABI 工具链的生成动作，gn gen 会直接报 "Input to target not generated by a
        # dependency"；交付件本来也只要 arm64 的 _64 那份。
        settings["use_v8_context_snapshot"] = "true" if arch == "arm64" else "false"
    if target_os == "linux":
        settings["blink_heap_inside_shared_library"] = "true"
        settings["v8_tls_used_in_library"] = "true"
        # The Linux kernel is dlopen'ed from a small helper, not linked into
        # the executable's initial ELF scope. PA-E's malloc shim in that .so
        # cannot reliably interpose libc's malloc_usable_size in child
        # processes: Skia can allocate with PA and query the pointer via
        # glibc, crashing renderer/GPU processes. Keep explicit Blink PA, but
        # route process-wide malloc through the system allocator.
        settings["use_partition_alloc_as_malloc"] = "false"
        # BRP assumes PA-E owns every malloc allocation; GN rejects this
        # combination, and leaving it on would be unsound even if accepted.
        settings["enable_backup_ref_ptr_support"] = "false"
    for key, value in settings.items():
        # GN evaluates args sequentially: keep assignments before later uses.
        pattern = re.compile(rf"(?m)^([ \t]*){key}[ \t]*=[^\n]*")
        matches = list(pattern.finditer(text))
        if len(matches) > 1:
            F.err(f"{path}: {key} 有多处赋值，请改为一处明确的配置")
        if matches:
            text = pattern.sub(lambda match: f"{match[1]}{key} = {value}", text)
        else:
            text = f"{key} = {value}\n" + text
    return text


def write_if_changed(path, text):
    F.log(f"生成 {path}")
    if not F.DRY_RUN:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            # Replace atomically so interruption never leaves half an args file.
            descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            temporary = Path(temporary)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                    stream.write(text)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)


def exclude_generated(paths):
    """把模块挂载和构建入口写进 src 的本地 Git exclude，避免被当成未跟踪改动。"""
    F.exclude_paths(SRC, paths, "模块挂载和构建入口")


def prepare_project(project):
    source = ROOT / project
    mount = SRC / "chrome/browser" / project
    if not (source / "BUILD.gn").is_file():
        F.err(f"缺少项目源码: {source}/BUILD.gn")
    if os.path.lexists(mount):
        if mount.resolve() != source.resolve():
            F.err(f"{mount} 已存在且不是指向 {source} 的链接；请先核对现有源码")
    else:
        F.log(f"挂载 {mount} -> {source}")
        if not F.DRY_RUN:
            mount.parent.mkdir(parents=True, exist_ok=True)
            if F.IS_WIN:
                F.run(["cmd", "/c", "mklink", "/J", mount, source])
            else:
                mount.symlink_to(source, target_is_directory=True)
    exclude_generated([f"chrome/browser/{project}", "arupa_build/"])
    # A separate GN root keeps upstream BUILD.gn clean when switching versions.
    # --root-target already limits the graph to this group's dependency closure.
    graph = SRC / "arupa_build" / project / "BUILD.gn"
    lines = ['# Generated by scripts/build.py; do not edit.', 'group("delivery") {', '  testonly = true']
    if project == "arupa_desktop":
        # bundle_hyphen_data: 产出 out/hyphen-data/{manifest.json,*.hyb}，正是交付包 kernel/hyphen-data/
        # 那一份（PC 侧 Mac/ArupaDelivery.props 逐件校验它）。它默认不在本工程的图里，得显式挂进来。
        lines += ['  deps = [ "//chrome/browser/arupa_desktop:arupa_kernel", "//content/shell:pak",',
                  '            "//third_party/hyphenation-patterns:bundle_hyphen_data" ]',
                  '  if (is_win || is_mac || is_linux) { deps += [ "//chrome/browser/arupa_desktop:render" ] }',
                  '  if (is_win) { deps += [ "//chrome/browser/arupa_desktop:kernel_host" ] }',
                  '  if (is_win || is_mac || is_linux) { deps += [ "//chrome/browser/arupa_desktop/plugin/host:arupa_plugin_host" ] }',
                  '  if (is_linux) { deps += [ "//sandbox/linux:chrome_sandbox" ] }']
    else:
        lines += ['  deps = [ "//chrome/browser/arupa_android/aar:arupa_kernel_aar", "//content/shell:pak" ]']
    lines += ['}']
    if project == "arupa_desktop":
        # Separate test root: normal delivery generation remains small, while
        # native acceptance can regenerate the same out dir with both roots.
        lines += [
            'group("native_acceptance") {',
            '  testonly = true',
            '  deps = [ ":delivery", "//chrome/browser/arupa_desktop:arupa_native_tests" ]',
            '}',
        ]
    write_if_changed(graph, "\n".join(lines + ['']))


def report_dirty_project(project):
    """内核仓（overlay）有未提交改动时点名告警：这些改动不在 git 里，一次 pull 就没了。

    为什么值得一条（2026-10-16 事故）：10-15 的「CPU 拉满 → OOM」修复（库式嵌入把
    FILE_EXE 指到子进程薄壳 + 无用可用沙箱时降级 --no-sandbox）当时**只存在于工作区的
    未提交改动**里，被一次 `git pull --tags origin flex/desktop` 清掉。后果是静默的：
    构建照旧成功、交付照旧出包，只有 zygote 又变回 .NET apphost → 二叉树爆炸 → OOM，
    事后从产物上完全看不出来。这里不拦构建（本地改内核是常态、也是唯一改法），
    只把「本次产物含未提交改动」说出来，并给出保留手段。

    只认 tracked 改动（--untracked-files=no）：未跟踪文件不会被 pull 清掉。
    """
    repo = ROOT / project
    if F.DRY_RUN or not (repo / ".git").exists():
        return
    # 直接调 git：走 F.run 会先把这条命令本身打进日志，告警反而被淹。
    completed = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                               cwd=str(repo), capture_output=True, text=True)
    if completed.returncode != 0:
        return  # 仓库异常不在这里拦：补丁应用与构建各自有更严的判据
    entries = [line for line in completed.stdout.splitlines() if line.strip()]
    if not entries:
        return
    listing = "\n".join(f"  {entry}" for entry in entries[:10])
    if len(entries) > 10:
        listing += f"\n  …另有 {len(entries) - 10} 项"
    F.log(f"⚠ {repo} 有 {len(entries)} 项**未提交**改动，本次产物包含它们；"
          f"内核仓的任何 pull/checkout 都会直接清掉（OOM 修复就是这么丢的）。"
          f"要长期保留：git -C {repo} commit，或存成 diff"
          f"（用 `git -C {repo} diff HEAD > fix.diff` —— 别用裸 git diff，它漏掉已 staged 的改动）：\n{listing}")


def kernel_delivery_prefix(target_os, cpu, version):
    """内核交付目录前缀，与 scripts/packaging/package-arupa_*.sh 的命名保持一致。

    桌面：`arupa-<os>-<arch>-<ver>-static-<n>`；Android：`arupa-android-<ver>-static-<n>`
    （一个交付里含两个 ABI，序号在所有架构间共用）。package 后按此前缀裁剪旧交付。"""
    if target_os == "android":
        return f"arupa-android-{version}-static-"
    return f"arupa-{target_os}-{cpu}-{version}-static-"


def package_command(args, target_os, arch, version):
    if target_os == "win":
        shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   ROOT / "scripts/packaging/package-arupa_desktop.ps1"]
    else:
        name = "android" if target_os == "android" else "desktop"
        command = ["bash", ROOT / f"scripts/packaging/package-arupa_{name}.sh"]
    command += ["--os", target_os, "--arch", arch, "--ver", version,
                "--dist-dir", args.dist_dir.resolve()]
    if args.zip:
        command.append("--zip")
    if args.num is not None:
        command += ["--num", str(args.num)]
    return command


def main(argv=None):
    # 当前环境缺 zh_CN locale，JVM 默认 ASCII 会导致中文 APK 文件名出现不可映射字符。
    # 仅当用户未显式设置时兜底为 C.UTF-8，供 gradle/JVM 子进程继承。
    os.environ.setdefault("LANG", "C.UTF-8")
    p = build_parser()
    args = p.parse_args(argv)
    F.DRY_RUN = args.dry_run
    project = ALIASES.get(args.project, args.project)
    args.project = project
    if args.sync_sdk and (project not in ("nomad_flutter", "panda_flutter") or args.delivery):
        p.error("--sync-sdk 仅适用于 nomad_flutter 和 panda_flutter，不能与 --delivery 同用")
    machine = (os.environ.get("PROCESSOR_ARCHITEW6432") if F.HOST_OS == "win" else None) or platform.machine()
    host_cpu = {"aarch64": "arm64", "amd64": "x64", "x86_64": "x64", "i386": "x86", "i686": "x86"}.get(machine.lower(), machine.lower())
    if project in ("nomad_flutter", "panda_flutter"):
        import nomad_flutter
        return nomad_flutter.run(ROOT, args, p, host_cpu)
    if args.env is None:
        args.env = "prod" if project in ("nomad_desktop", "panda_desktop") else "test"
    # 浏览器工程与内核工程按前缀区分：arupa_* 是内核，nomad_* 是浏览器外壳。
    is_browser = project in ("nomad_desktop", "nomad_android", "panda_desktop")
    is_android = project in ("arupa_android", "nomad_android")
    if args.env == "prod" and not is_browser:
        p.error("--env 仅用于浏览器工程")
    target_os = args.os or ("android" if is_android else F.HOST_OS)
    target_os = normalize_os(target_os)
    if target_os not in MATRIX or is_android != (target_os == "android"):
        p.error("桌面项目仅支持 win/mac/linux；Android 项目仅支持 android")
    if project == "panda_desktop":
        if target_os == "mac":
            p.error("Panda macOS 请使用 bash start.sh panda_desktop [release] [test|prod] [--dmg]")
        if args.env == "test" and not args.no_netdisk:
            F.log("Panda 测试包跳过熊猫网盘；网盘随生产包交付")
            args.no_netdisk = True
    arch = args.arch or ("all" if project == "arupa_android" else "arm64" if is_android else host_cpu)
    try:
        arches = architectures(target_os, arch)
    except ValueError as exc:
        p.error(str(exc))
    actions = args.actions or ["all"]
    if set(actions) - {"gen", "build", "package", "publish", "all"}:
        p.error("动作只支持 gen / build / package / publish / all；依赖下载请使用 fetch")
    actions = set(actions)
    if "all" in actions:
        # publish 不并入 all：发版是显式动作，不该因为一条 all 把产物推出去。
        actions = {"build", "package"} if is_browser else {"gen", "build", "package"}
    if "publish" in actions and is_browser:
        p.error("publish 仅支持内核交付（arupa_desktop / arupa_android）")
    if args.dmg and (project != "nomad_desktop" or target_os != "mac" or "package" not in actions):
        p.error("--dmg 仅用于 Nomad macOS package")
    if args.link == "dynamic" and (is_browser or target_os == "android" or "package" in actions):
        p.error("Android、浏览器和交付打包仅支持 static；arupa_desktop dynamic 可执行 gen/build")
    if (args.jobs is not None and args.jobs < 1) or (args.num is not None and args.num < 1):
        p.error("--jobs / --num 必须大于 0")
    if args.keep < 0:
        p.error("--keep 不能为负数")
    # 动作在内部是集合，日志里看不出先后；all 展开后到底要跑哪几个也读不出来。
    # 入口处打一遍实际次序，后面每个动作再有分隔行，整段日志可按动作切分。
    F.log("本次动作: " + " → ".join(name for name in ACTIONS_ORDER if name in actions))
    if args.jobs is None:
        if "build" in actions and not is_browser:
            args.jobs, reason = automatic_jobs()
            F.log(f"自动并发任务数: {args.jobs}（{reason}）")
        else:
            args.jobs = 8 if is_browser else 1
    elif "build" in actions:
        F.log(f"使用指定并发任务数: {args.jobs}")
    required_host = host_for(target_os)
    # 只推送不构建时放宽宿主限制：交付包可能是在别的机器上打好的。
    if not args.dry_run and F.HOST_OS != required_host and actions != {"publish"}:
        p.error(f"{target_os} 构建需要 {required_host} 宿主（当前 {F.HOST_OS}）")
    version = args.ver if is_browser and args.ver else F.chromium_version()
    if args.ver and args.ver != version:
        p.error(f"--ver {args.ver} 与 src/chrome/VERSION {version} 不一致，请先 fetch 指定版本")
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version):
        p.error("版本必须是 Chromium 四段版本号 X.Y.Z.W")
    if is_browser:
        # Nomad 的 macOS publish 也会现场编译 Swift 辅助库。此前浏览器分支在
        # prepare_mac_toolchain() 之前提前 return，导致普通 `build.sh nomad_desktop`
        # 沿用系统 xcode-select/CommandLineTools 的混合环境：swiftc 与 SDK 版本不一致。
        # 在进入 Nomad 后端前统一选择完整 Xcode，并把 DEVELOPER_DIR 传给 dotnet/MSBuild。
        if target_os == "mac" and ("build" in actions or args.dmg):
            prepare_mac_toolchain(F.load_config())
        if project == "panda_desktop":
            import panda as backend
        else:
            import nomad as backend
        backend.run(ROOT, args, project, target_os, arches, version, actions)
        F.log("浏览器构建计划完成（未执行）" if args.dry_run else "浏览器构建流程完成")
        return 0
    if "package" in actions and not args.dry_run:
        attachments = ROOT / "package" / ("package_android" if is_android else "package_desktop")
        if not attachments.is_dir():
            F.err(f"缺少交付附件目录: {attachments}")
    cfg = F.load_config()
    F.tool_environment(cfg)  # PATH only; never bootstrap or fetch during build.
    if target_os == "mac" and actions & {"gen", "build"}:
        prepare_mac_toolchain(cfg)
    if actions & {"gen", "build"}:
        if not (SRC / "BUILD.gn").is_file():
            F.err("缺少 Chromium 源码，请先 fetch")
        gn = SRC / {"win": "buildtools/win/gn.exe", "mac": "buildtools/mac/gn", "linux": "buildtools/linux64/gn"}[required_host]
        ninja = SRC / ("third_party/ninja/ninja.exe" if target_os == "win" else "third_party/ninja/ninja")
        if not args.dry_run:
            for tool in (gn, ninja):
                if not tool.is_file():
                    F.err(f"缺少工具 {tool}；请先运行 fetch（含 hooks）")
            verify_deps(version)
        config_path = args_template(target_os, args.args)
        templates = {cpu: render_args(config_path, target_os, cpu, args.link) for cpu in arches}
        native_tools.kernel_check(target_os, arches)
        # 内核仓自带的 Chromium 侧补丁必须在 **gen 之前** 打进 src：GN 会核对 BUILD.gn 里
        # 列出的源文件是否存在，内核代码也直接 include 这些新增头。缺了它们的症状是编译期
        # 一句 "file not found"，看着像内核代码写错了（详见 scripts/kernel_src_patches.py）。
        try:
            kernel_src_patches.ensure_applied(SRC, ROOT / project / "patches",
                                              dry_run=args.dry_run)
        except kernel_src_patches.PatchError as exc:
            F.err(str(exc))
        # 就在最容易被丢的地方喊一声：内核仓的未提交改动不在 git 里（见函数注释）。
        report_dirty_project(project)
        if target_os == "linux":
            if args.dry_run:
                F.log("(dry-run) 检查 V8 共享库 TLS 配置")
            else:
                try:
                    prepare_v8_tls(SRC)
                except (OSError, ValueError) as exc:
                    F.err(str(exc))
        F.log(f"GN 配置: {config_path}（arch={arch}, link={args.link}）")
        prepare_project(project)
        # 编译前检测是否已有其它编译进程，冲突时需用户确认（-y 自动通过）。
        if not (args.dry_run or _confirm_abort_active_builds(args, actions)):
            F.err("检测到其它编译进程且未获确认，中止本次构建；确认关闭后重新执行")
        for cpu in arches:
            out = SRC / "out" / f"arupa-{target_os}-{cpu}-{version}{'-static' if args.link == 'static' else ''}"
            template = templates[cpu]
            stamp = out / "arupa-build.json"
            identity = {"project": project, "os": target_os, "arch": cpu, "version": version, "link": args.link}
            if "gen" in actions or ("build" in actions and not (out / "build.ninja").exists()):
                F.action("gen", f"{project} {target_os}/{cpu}")
                # Invalidate the old success marker BEFORE changing configuration.
                # A failed gen must never authorize building the previous graph.
                if not args.dry_run:
                    stamp.unlink(missing_ok=True)
                write_if_changed(out / "args.gn", template)
                root_target = f"//arupa_build/{project}:delivery"
                # 同一标签再传 --root-pattern 生成的 build.ninja 与只传 --root-target 完全一致
                # （实测 24784 条 build 规则逐字节相同），却会让 GN 额外做一次生成输入校验，
                # 在 Android 的 java build_config 目标上误报 58 个 "Input to target not
                # generated by a dependency" 并以退出码 1 结束，所以只限制 root target。
                try:
                    F.run([gn, "gen", out, f"--root-target={root_target}"], SRC, tee=True)
                except subprocess.CalledProcessError as error:
                    # GN 把错误打在 stdout、进度打在 stderr，两条流都要看。
                    hint = gn_failure_hint(f"{error.stderr or ''}\n{error.output or ''}", version)
                    if hint is None:
                        raise
                    F.err(hint)
                write_if_changed(stamp, json.dumps(identity, indent=2) + "\n")
            elif "build" in actions and not args.dry_run:
                # args.gn 由本脚本以 UTF-8 写出（含中文注释），必须显式按 UTF-8 回读：
                # Windows 中文环境的默认编码是 GBK，回读时会直接抛 UnicodeDecodeError。
                stamped = json.loads(stamp.read_text(encoding="utf-8")) if stamp.exists() else {}
                if stamped.get("identity", stamped) != identity \
                        or (out / "args.gn").read_text(encoding="utf-8") != template:
                    F.err(f"{out} 配置不匹配；请先执行 gen")
            if "build" in actions:
                F.action("build", f"{project} {target_os}/{cpu}（-j {args.jobs}）")
                source_before = None
                if project == "arupa_desktop" and not args.dry_run:
                    source_before = source_provenance.capture(ROOT, out / "args.gn")
                    # A failed rebuild must not leave the prior successful stamp.
                    stamp.unlink(missing_ok=True)
                F.run([ninja, "-C", out, "-j", str(args.jobs),
                       *[t.removeprefix('//') for t in build_targets(project, target_os, cpu, out)]], SRC)
                if source_before is not None:
                    source_after = source_provenance.capture(ROOT, out / "args.gn")
                    if source_before != source_after:
                        F.err("桌面内核构建期间源码发生变化；请重新 build")
                    artifacts = source_provenance.build_artifacts(out, target_os)
                    built = source_provenance.built_stamp(identity, source_after, artifacts)
                    write_if_changed(stamp, json.dumps(built, indent=2) + "\n")
    if "package" in actions:
        # Android's packager combines both ABIs in one delivery when arch=all.
        package_arches = (arch,) if target_os == "android" else arches
        dist_dir = args.dist_dir.resolve()
        for cpu in package_arches:
            F.action("package", f"{project} {target_os}/{cpu}")
            prefix = kernel_delivery_prefix(target_os, cpu, version)
            if args.dry_run:
                F.log(f'(dry-run) 清理残留（*.trash-*/.publish-* 等）并保留最近 {args.keep} 份交付: '
                      f'{dist_dir}/{prefix}<n>')
            else:
                # 打包前清掉中断/反复重建留下的整份旁置拷贝（每个近 800MB），顺带腾出磁盘。
                deliveries.clean_stale_directories(dist_dir)
                if project == "arupa_desktop":
                    out = SRC / "out" / f"arupa-{target_os}-{cpu}-{version}{'-static' if args.link == 'static' else ''}"
                    identity = {"project": project, "os": target_os, "arch": cpu,
                                "version": version, "link": args.link}
                    source_provenance.validate_kernel_stamp(ROOT, out, target_os, identity)
            # The packager starts a nested ABI-facade generator.  Keep an
            # explicitly selected SDK available to that child as well; without
            # this hand-off, `--dotnet` worked for Nomad but was silently
            # ignored by Arupa packaging on hosts where dotnet is not on PATH.
            previous_package_dotnet = os.environ.get("ARUPA_DOTNET")
            if args.dotnet:
                os.environ["ARUPA_DOTNET"] = os.path.expanduser(args.dotnet)
            try:
                F.run(package_command(args, target_os, cpu, version), ROOT)
            finally:
                if args.dotnet:
                    if previous_package_dotnet is None:
                        os.environ.pop("ARUPA_DOTNET", None)
                    else:
                        os.environ["ARUPA_DOTNET"] = previous_package_dotnet
            if not args.dry_run:
                # 出包即核：这份内核里「zygote 从薄壳 arupa_render 起」的护栏还在不在。
                # 护栏是 overlay 里的未提交改动，被 pull 静默清掉过一次（见 debug-nomad-cpu-oom.md）。
                number = deliveries.newest_number(dist_dir, prefix)
                if number and target_os in kernel_oom_guard.KERNEL_MARKERS:
                    kernel_oom_guard.report_delivery(dist_dir / f'{prefix}{number}', target_os)
                # 只在本次打包成功后裁剪旧交付：失败时上一份仍留着可回退。
                deliveries.prune(dist_dir, prefix, args.keep,
                                 args.num or deliveries.newest_number(dist_dir, prefix))
    if "publish" in actions:
        F.action("publish", f"{project} {target_os}/{arch}")
        dist_dir = args.dist_dir.resolve()
        prefix = publish.delivery_prefix(target_os, arch, version, args.link)
        requested = publish.selector(args.file, args.num)
        if requested is None and "package" in actions and not args.dry_run:
            # 同一次调用里刚打过包：优先推刚产出的那一份，而不是「碰巧最大的 zip」。
            requested = deliveries.newest_number(dist_dir, prefix) or None
        archive = publish.select_archive(dist_dir, prefix, requested)
        identity = publish.parse_artifact(archive.name)
        if args.ver and args.ver != identity.version:
            F.err(f"--ver {args.ver} 与交付包 {archive.name} 的版本不一致")
        publish.push(archive,
                     url=args.url or F.cget(cfg, "publish_url"),
                     token=args.token or F.cget(cfg, "publish_upload_token"),
                     allow_http=args.allow_http,
                     platform=args.platform,
                     version=identity.version,
                     replace=args.replace)
    F.log("构建流程完成" if not args.dry_run else "构建计划完成（未执行）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
