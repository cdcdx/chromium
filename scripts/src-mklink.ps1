#!/usr/bin/env pwsh
# 在仓库根目录建立 src_out 链接，指向 src\out，方便直接从工作区访问构建产物。
# 优先创建符号链接；当前账号无创建符号链接的权限时，退化为目录联接（Junction）。
#
# 用法:
#   .\scripts\src-mklink.ps1               使用默认位置（仓库根 src_out -> src\out）
#   .\scripts\src-mklink.ps1 -Force        已有链接指向别处时先删除再重建
#   .\scripts\src-mklink.ps1 -Path D:\x -Target D:\y
param(
    [string] $Path,
    [string] $Target,
    [switch] $Force
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Path) { $Path = Join-Path $Root 'src_out' }
if (-not $Target) { $Target = Join-Path $Root 'src\out' }

function Fail([string] $Message) {
    [Console]::Error.WriteLine("[ERROR] $Message")
    exit 1
}

# 判断是否是指向目录的链接（符号链接或 Junction）
function Test-Link([System.IO.FileSystemInfo] $Item) {
    return [bool] ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

# 取链接的真实目标：Junction 可能带 \\?\ 前缀，符号链接可能是相对路径。
function Get-LinkTarget([string] $Link) {
    $raw = @((Get-Item -LiteralPath $Link -Force).Target)[0]
    if ([string]::IsNullOrEmpty($raw)) { return $null }
    $raw = $raw -replace '^\\\\\?\\', ''
    if (-not [IO.Path]::IsPathRooted($raw)) {
        $raw = Join-Path (Split-Path -Parent $Link) $raw
    }
    return [IO.Path]::GetFullPath($raw).TrimEnd('\')
}

# 只删除链接本身，不递归进目标目录（Directory.Delete 不跟随重解析点）
function Remove-Link([string] $Link) {
    [IO.Directory]::Delete($Link, $false)
    if (Test-Path -LiteralPath $Link) { throw "无法删除已有的链接：$Link" }
}

if (-not (Test-Path -LiteralPath $Target)) {
    Fail "目标目录不存在：$Target（请先完成一次内核构建，生成 src\out）"
}
$Target = (Resolve-Path -LiteralPath $Target).Path

if (Test-Path -LiteralPath $Path) {
    $existing = Get-Item -LiteralPath $Path -Force
    if (-not (Test-Link $existing)) {
        $kind = if ($existing.PSIsContainer) { '目录' } else { '文件' }
        Fail "$Path 已存在，但不是链接（$kind）；请确认后手动删除再重试。"
    }
    # 解析链接后与目标比较，避免符号链接相对路径、Junction 的 \\?\ 前缀造成误判。
    $actual = Get-LinkTarget $Path
    if ($actual -eq $Target.TrimEnd('\')) {
        Write-Host "已存在且指向正确：$Path -> $actual（$($existing.LinkType)）"
        exit 0
    }
    $shown = if ($actual) { $actual } else { '未知目标' }
    if (-not $Force) {
        Fail "$Path 已指向 $shown；如需重建请加 -Force"
    }
    Remove-Link $Path
    Write-Host "已删除旧链接：$Path -> $shown"
}

$LinkType = $null
try {
    New-Item -ItemType SymbolicLink -Path $Path -Target $Target -ErrorAction Stop | Out-Null
    $LinkType = 'SymbolicLink'
} catch {
    Write-Host "创建符号链接失败：$($_.Exception.Message)"
    Write-Host '尝试退化为目录联接（Junction）…'
    try {
        New-Item -ItemType Junction -Path $Path -Target $Target -ErrorAction Stop | Out-Null
        $LinkType = 'Junction'
    } catch {
        Fail "创建 Junction 也失败：$($_.Exception.Message)（符号链接需要开发者模式或管理员权限）"
    }
}

$created = Get-Item -LiteralPath $Path -Force
Write-Host "创建完成：$Path -> $($created.Target -join ', ')（$LinkType）" -ForegroundColor Green
