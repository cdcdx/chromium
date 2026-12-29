#!/usr/bin/env pwsh
# Windows 编译入口，转发到 one.ps1 的 build 子命令。
# 用法: .\start.ps1 [arupa|nomad_flutter|panda_flutter|nomad_desktop|panda_desktop|publish|all] [release|debug] [test|prod] [--zip]
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$One = Join-Path $Root 'one.ps1'
$Jobs = 8
$LockDir = Join-Path $Root 'out\.build.lock'

function Stop-Usage([string] $Message) {
    [Console]::Error.WriteLine("[ERROR] $Message")
    exit 1
}

# 与 start.sh 共用构建锁。先写入 PID 再原子改名，避免另一入口看见空锁。
function Enter-BuildLock {
    $Pending = "$LockDir.$([guid]::NewGuid())"
    [void] [IO.Directory]::CreateDirectory($Pending)
    try {
        [IO.File]::WriteAllText((Join-Path $Pending 'pid'), "$PID")
        for ($Attempt = 0; $Attempt -lt 3; $Attempt++) {
            try {
                [IO.Directory]::Move($Pending, $LockDir)
                return
            } catch [IO.IOException], [UnauthorizedAccessException] {
                if (-not [IO.Directory]::Exists($LockDir)) {
                    # 新建目录的句柄可能还未释放。短暂重试后保留原始异常。
                    if ($Attempt -eq 2) { throw }
                    Start-Sleep -Milliseconds (150 * ($Attempt + 1))
                    continue
                }
            }
            $OwnerFile = Join-Path $LockDir 'pid'
            $Owner = Get-Content -LiteralPath $OwnerFile -ErrorAction SilentlyContinue -First 1
            if ($Owner -match '^[0-9]+$' -and (Get-Process -Id $Owner -ErrorAction SilentlyContinue)) {
                Stop-Usage "已有构建在运行（PID $Owner），已中止"
            }
            if (-not $Owner) {
                # Bash 在 mkdir 后写 pid，给它留出完成写入的时间。
                Start-Sleep -Milliseconds 150
                if ([IO.File]::Exists($OwnerFile)) { continue }
            }
            # 仅清理已失效的锁文件和空目录。
            [IO.File]::Delete($OwnerFile)
            [IO.Directory]::Delete($LockDir)
        }
        Stop-Usage "获取构建锁失败 $LockDir"
    } finally {
        if ([IO.Directory]::Exists($Pending)) {
            [IO.File]::Delete((Join-Path $Pending 'pid'))
            [IO.Directory]::Delete($Pending)
        }
    }
}

$Command = if ($args.Count -ge 1 -and $args[0]) { ([string] $args[0]).ToLowerInvariant() } else { 'all' }
$Positionals = @()
$UseZip = $false
foreach ($Argument in ($args | Select-Object -Skip 1)) {
    $Token = ([string] $Argument).ToLowerInvariant()
    switch ($Token) {
        '--zip' { $UseZip = $true }
        '--dmg' { Stop-Usage '--dmg 仅适用于 macOS。Windows 可用 --zip 额外生成 ZIP。' }
        default {
            if ($Token.StartsWith('-')) {
                Stop-Usage "未知选项 $Argument"
            }
            $Positionals += $Token
        }
    }
}
if ($Positionals.Count -gt 2) { Stop-Usage '参数过多，请运行 .\start.ps1 help 查看用法。' }

$Variant = if ($Positionals.Count -ge 1 -and $Positionals[0]) { $Positionals[0] } else { 'release' }
$ApiEnv = if ($Positionals.Count -ge 2 -and $Positionals[1]) { $Positionals[1] } else { 'prod' }
if ($UseZip -and $Command -notin 'nomad_desktop', 'panda_desktop', 'all') {
    Stop-Usage '--zip 适用于 nomad_desktop、panda_desktop 和 all。'
}

# 单步执行：标题 + one.ps1 参数。失败即中止，退出码透传（对应 bash 的 set -e）。
# 原生命令的 stderr 在 one.ps1 内已降级为 Continue（见其顶部注释），
# 这里保持 Stop，只捕获脚本级错误。
function Invoke-Step {
    param(
        [string] $Title,
        [string[]] $OneArgs
    )

    Write-Host ''
    Write-Host ''
    Write-Host "=======> $Title" -ForegroundColor Cyan
    & $One @OneArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

function Invoke-ArupaBuild {
    Invoke-Step 'arupa gen build' @('build', 'arupa_desktop', 'gen', 'build', '--jobs', "$Jobs")
    Invoke-Step 'arupa package' @('build', 'arupa_desktop', 'package', '--zip')
}

function Invoke-ArupaPublish {
    Invoke-Step 'arupa publish' @('build', 'arupa_desktop', 'publish')
}

function Invoke-BrowserBuild {
    param([string] $Project, [string] $Variant, [string] $EnvName, [bool] $Zip)

    $PackageArgs = @('build', $Project, 'package', '--variant', $Variant, '--env', $EnvName)
    if ($Zip) { $PackageArgs += '--zip' }

    Invoke-Step "$Project build ($Variant, $EnvName)" @('build', $Project, 'build', '--variant', $Variant, '--env', $EnvName)
    Invoke-Step "$Project package ($Variant, $EnvName)" $PackageArgs
}

function Show-Usage {
    Write-Host @'
用法: .\start.ps1 [命令] [构建配置] [后端环境] [--zip]

  arupa                                     编译 + 打包 arupa 内核
  nomad_flutter [release|debug] [test|prod]  编译 + 打包 Nomad Flutter（默认 release + prod）
  panda_flutter [release|debug] [test|prod]  编译 + 打包 Panda Flutter（默认 release + prod）
  nomad_desktop [release|debug] [test|prod]  编译 + 打包 Nomad 桌面版（默认 release + prod）
  panda_desktop [release|debug] [test|prod]  编译 + 打包 Panda 桌面版（默认 release + prod）
  publish                                   推送 arupa 交付包
  all [release|debug] [test|prod]           编译 arupa、nomad_desktop 和 panda_desktop（默认 release + prod，panda 使用 release）
  help                                      显示本帮助

后端环境 prod 会以 --env prod 传递，生成生产包（产物目录带 -prod 后缀）。
桌面版默认生成交付目录。添加 --zip 会同时生成 ZIP。
熊猫网盘随 Panda 的 prod 包交付。
'@
}

# 浏览器参数先校验，确保 all 模式也在构建内核前发现输入错误。
if ($Command -in 'nomad_flutter', 'panda_flutter', 'nomad_desktop', 'panda_desktop', 'all') {
    if ($Variant -notin 'release', 'debug') {
        Stop-Usage "未知构建配置 $Variant（可选 release / debug）"
    }
    if ($ApiEnv -notin 'test', 'prod') {
        Stop-Usage "未知后端环境 $ApiEnv（可选 test / prod）"
    }
}

$NeedsLock = $Command -in 'arupa', 'nomad_flutter', 'panda_flutter', 'nomad_desktop', 'panda_desktop', 'all'
if ($NeedsLock) { Enter-BuildLock }
try {
    switch ($Command) {
        { $_ -in 'nomad_flutter', 'panda_flutter' } {
            Invoke-Step "$Command build + package ($Variant, $ApiEnv)" @('build', $Command, 'build', 'package', '--variant', $Variant, '--env', $ApiEnv, '--sync-sdk')
        }
        'arupa' {
            Invoke-ArupaBuild
        }
        { $_ -in 'nomad_desktop', 'panda_desktop' } {
            Invoke-BrowserBuild $Command $Variant $ApiEnv $UseZip
        }
        'publish' {
            Invoke-ArupaPublish
        }
        'all' {
            Invoke-ArupaBuild
            Invoke-BrowserBuild 'nomad_desktop' $Variant $ApiEnv $UseZip
            Invoke-BrowserBuild 'panda_desktop' 'release' $ApiEnv $UseZip
        }
        { $_ -in 'help', '-h', '--help' } {
            Show-Usage
        }
        default {
            Write-Host "[ERROR] 未知命令: $Command" -ForegroundColor Red
            Write-Host ''
            Show-Usage
            exit 1
        }
    }
} finally {
    if ($NeedsLock) {
        $OwnerFile = Join-Path $LockDir 'pid'
        if ((Get-Content -LiteralPath $OwnerFile -ErrorAction SilentlyContinue -First 1) -eq "$PID") {
            [IO.File]::Delete($OwnerFile)
            [IO.Directory]::Delete($LockDir)
        }
    }
}
