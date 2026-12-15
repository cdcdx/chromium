#!/usr/bin/env bash
# 在仓库根目录建立 src_out 链接，指向 src/out，方便直接从工作区访问构建产物。
# 与 scripts/src-mklink.ps1 行为一致；macOS / Linux 原生支持符号链接，无需 Junction 兜底。
#
# 用法:
#   ./scripts/src-mklink.sh                          使用默认位置（仓库根 src_out -> src/out）
#   ./scripts/src-mklink.sh --force                  已有链接指向别处时先删除再重建
#   ./scripts/src-mklink.sh --path /tmp/l --target /tmp/t
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LINK_PATH="$ROOT/src_out"
TARGET_PATH="$ROOT/src/out"
FORCE=0

usage() {
    cat <<'EOF'
用法: ./scripts/src-mklink.sh [选项]

  -p, --path <路径>     链接位置（默认：仓库根 src_out）
  -t, --target <目录>   链接目标（默认：仓库根 src/out）
  -f, --force           已有链接指向别处时，先删除旧链接再重建
  -h, --help            显示本帮助

只删除链接本身，不会递归删除目标目录；普通文件或目录占位时直接报错，需手动处理。
EOF
}

fail() {
    printf '[ERROR] %s\n' "$1" >&2
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        -p|--path)
            [ $# -ge 2 ] || fail "$1 需要一个值"
            LINK_PATH="$2"
            shift 2
            ;;
        -t|--target)
            [ $# -ge 2 ] || fail "$1 需要一个值"
            TARGET_PATH="$2"
            shift 2
            ;;
        -f|--force)
            FORCE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "未知参数：$1（运行 --help 查看用法）"
            ;;
    esac
done

# 目标必须是真实目录，并取物理路径用于比较（避免相对路径、末尾斜杠造成误判）。
[ -d "$TARGET_PATH" ] || fail "目标目录不存在：$TARGET_PATH（请先完成一次内核构建，生成 src/out）"
TARGET_PATH="$(cd "$TARGET_PATH" && pwd -P)"

if [ -L "$LINK_PATH" ]; then
    # 悬空链接 cd 会失败，按“未知目标”处理，交给 --force 重建。
    ACTUAL="$(cd "$LINK_PATH" 2>/dev/null && pwd -P || true)"
    if [ "$ACTUAL" = "$TARGET_PATH" ]; then
        printf '已存在且指向正确：%s -> %s（符号链接）\n' "$LINK_PATH" "$ACTUAL"
        exit 0
    fi
    if [ "$FORCE" -ne 1 ]; then
        fail "$LINK_PATH 已指向 ${ACTUAL:-未知目标}；如需重建请加 --force"
    fi
    # rm 删除的是链接本身，不会进入目标目录。
    rm -- "$LINK_PATH"
    printf '已删除旧链接：%s -> %s\n' "$LINK_PATH" "${ACTUAL:-未知目标}"
elif [ -e "$LINK_PATH" ]; then
    fail "$LINK_PATH 已存在，但不是链接；请确认后手动删除再重试。"
fi

ln -s -- "$TARGET_PATH" "$LINK_PATH"
[ -L "$LINK_PATH" ] && [ -e "$LINK_PATH" ] || fail "创建链接失败：$LINK_PATH"
printf '创建完成：%s -> %s（符号链接）\n' "$LINK_PATH" "$TARGET_PATH"
