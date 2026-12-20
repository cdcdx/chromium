#!/usr/bin/env bash
# 编译入口（macOS / Linux / Windows Git Bash）
# 用法: ./start.sh [arupa|flutter|nomad|panda|publish|all] [release|debug] [test|prod] [--dmg|--zip]
set -euo pipefail

# export NomadApiEnvironment=test

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ONE="$ROOT/one.sh"
JOBS=8
LOCK_DIR="$ROOT/out/.build.lock"

# 构建互斥：两次构建并发会互相删掉 out/.publish-* 暂存目录、抢占 obj 产物
# （Avalonia AVLN9999 "file in use"），因此同一时间只允许一个构建。
# macOS 自带 bash 3.2 没有 flock，用 mkdir 的原子性实现，持有者出错时按 PID 判定残留。
build_holder_alive() {
    if [[ -r /proc/$$/winpid ]]; then
        # Git Bash 的 kill -0 只识别 MSYS PID，PowerShell 使用 Windows PID。
        ps -W | awk -v pid="$1" '$4 == pid { found=1 } END { exit !found }'
    else
        kill -0 "$1" 2>/dev/null
    fi
}

acquire_build_lock() {
    mkdir -p "$ROOT/out"
    local retries=0 owner=$$
    if [[ -r /proc/$$/winpid ]]; then owner="$(cat /proc/$$/winpid)"; fi
    while ! mkdir "$LOCK_DIR" 2>/dev/null; do
        local holder
        holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
        if [ -n "$holder" ] && build_holder_alive "$holder"; then
            printf '[ERROR] 已有构建在运行（PID %s），并发构建会互相破坏产物，已中止\n' "$holder" >&2
            exit 1
        fi
        rm -rf "$LOCK_DIR"
        retries=$((retries + 1))
        if [ "$retries" -gt 2 ]; then
            printf '[ERROR] 获取构建锁失败: %s\n' "$LOCK_DIR" >&2
            exit 1
        fi
    done
    printf '%s' "$owner" > "$LOCK_DIR/pid"
    trap 'rm -rf "$LOCK_DIR"' EXIT INT TERM
}

# 单步执行：标题 + build.py 参数。失败即中止（set -e），退出码透传。
step() {
    local title="$1"
    shift
    printf '\n\n=======> %s\n' "$title"
    bash "$ONE" build "$@"
}

build_arupa() {
    step 'arupa gen build' arupa_desktop gen build --jobs "$JOBS"
    step 'arupa package' arupa_desktop package --zip
}

publish_arupa() {
    step 'arupa publish' arupa_desktop publish
}

build_browser() {
    local product="$1" variant="$2" env_name="$3" format="$4"
    if [[ "$format" == --dmg ]]; then
        step "$product build + package DMG ($variant, $env_name)" "${product}_desktop" build package \
            --variant "$variant" --env "$env_name" --dmg
    else
        step "$product build ($variant, $env_name)" "${product}_desktop" build --variant "$variant" --env "$env_name"
        step "$product package ($variant, $env_name)" "${product}_desktop" package \
            --variant "$variant" --env "$env_name" ${format:+"$format"}
    fi
}

build_panda() {
    local variant="$1" env_name="$2" format="$3"
    if [[ "$(uname -s)" == Darwin ]]; then
        python3 -B "$ROOT/scripts/package_panda_macos.py" --env "$env_name" ${format:+"$format"}
    else
        build_browser panda "$variant" "$env_name" "$format"
    fi
}

# 与 build.py 的 choices 保持一致；非法值立刻报错，避免构建到一半才失败
check_variant() {
    case "$1" in
        release|debug) ;;
        *)
            printf '[ERROR] 未知构建配置: %s（可选 release / debug）\n' "$1" >&2
            exit 1
            ;;
    esac
}

check_env() {
    case "$1" in
        test|prod) ;;
        *)
            printf '[ERROR] 未知后端环境: %s（可选 test / prod）\n' "$1" >&2
            exit 1
            ;;
    esac
}

usage() {
    cat <<'EOF'
用法: ./start.sh [命令] [构建配置] [后端环境] [--dmg|--zip]

  arupa                            编译 + 打包 arupa 内核
  flutter [release|debug]          同步 dist 最新匹配的 SDK 锁，编译到 dist/nomad-flutter-*（macOS 默认 debug，其余 release，SIT）
  nomad [release|debug] [test|prod] 编译 + 打包 Nomad（默认 release + prod）
  panda [release|debug] [test|prod] 编译 + 打包 Panda（默认 release + prod，macOS 仅 release）
  publish                          推送 arupa 交付包
  all [release|debug] [test|prod]   编译 Arupa、Nomad 和 Panda（默认 prod，Panda 使用 release）
  help                             显示本帮助

后端环境 prod 生成生产包（产物目录带 -prod）。
all 显式指定后端环境时同时用于 Nomad 和 Panda。
Panda 的熊猫网盘随生产包交付。
macOS 默认交付 .app；为 nomad、panda 或 all 指定 --dmg 可生成 DMG。
Windows/Linux 默认交付目录；指定 --zip 同时生成 ZIP。
EOF
}

# 命令 / 配置均按小写解析，与 start.ps1 的大小写不敏感行为保持一致
# 注意：使用 tr 而非 ${var,,}，macOS 自带 bash 3.2 不支持后者的扩展语法
lower() {
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

parse_browser_args() {
    local position=0 arg host_os
    variant=release
    env_name=prod
    package_format=''
    for arg in "$@"; do
        case "$arg" in
            --dmg|--zip)
                if [[ -n "$package_format" && "$package_format" != "$arg" ]]; then
                    printf '[ERROR] --dmg 和 --zip 不能同时使用\n' >&2
                    exit 1
                fi
                package_format="$arg"
                ;;
            -*) printf '[ERROR] 未知打包选项: %s\n' "$arg" >&2; exit 1 ;;
            *)
                case "$position" in
                    0) variant="$(lower "${arg:-release}")" ;;
                    1) env_name="$(lower "${arg:-prod}")" ;;
                    *) printf '[ERROR] 多余的打包参数: %s\n' "$arg" >&2; exit 1 ;;
                esac
                position=$((position + 1))
                ;;
        esac
    done
    host_os="$(uname -s)"
    if [[ "$package_format" == --dmg && "$host_os" != Darwin ]]; then
        printf '[ERROR] --dmg 仅用于 macOS 打包\n' >&2
        exit 1
    fi
    if [[ "$package_format" == --zip && "$host_os" == Darwin ]]; then
        printf '[ERROR] macOS 安装镜像请使用 --dmg；--zip 用于 Windows/Linux\n' >&2
        exit 1
    fi
    check_variant "$variant"
    check_env "$env_name"
}

cmd="$(lower "${1:-all}")"
case "$cmd" in
    flutter)
        if [[ $# -gt 2 ]]; then
            printf '[ERROR] 用法: bash start.sh flutter [release|debug]\n' >&2
            exit 1
        fi
        default_variant=release
        if [[ "$(uname -s)" == Darwin ]]; then default_variant=debug; fi
        variant="$(lower "${2:-$default_variant}")"
        check_variant "$variant"
        acquire_build_lock
        bash "$ROOT/build.sh" nomad_flutter build package --variant "$variant" --sync-sdk
        ;;
    arupa)
        acquire_build_lock
        build_arupa
        ;;
    nomad)
        parse_browser_args "${@:2}"
        acquire_build_lock
        build_browser nomad "$variant" "$env_name" "$package_format"
        ;;
    panda)
        parse_browser_args "${@:2}"
        if [[ "$(uname -s)" == Darwin && "$variant" != release ]]; then
            printf '[ERROR] Panda macOS 打包需要 release 配置\n' >&2
            exit 1
        fi
        acquire_build_lock
        build_panda "$variant" "$env_name" "$package_format"
        ;;
    publish)
        publish_arupa
        ;;
    all)
        parse_browser_args "${@:2}"
        acquire_build_lock
        build_arupa
        build_browser nomad "$variant" "$env_name" "$package_format"
        build_panda release "$env_name" "$package_format"
        ;;
    help|-h|--help)
        usage
        ;;
    *)
        printf '[ERROR] 未知命令: %s\n\n' "$cmd" >&2
        usage >&2
        exit 1
        ;;
esac
