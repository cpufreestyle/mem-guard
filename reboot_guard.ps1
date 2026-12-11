# 内核池兜底重启（v1.29.25）。
#
# 为什么需要它：内核分页池 / 非分页池由驱动分配，用户态清工作集动不了它，
# 只有重启能回收。实测本机（15.86GB 物理）45 天未重启时池涨到 8.85GB，
# 重启后回落到 1.70GB。本脚本把「按池压力 + 时间窗」的重启做成自动兜底，
# 避免用户忘了手动重启，内存长期被吃光。
#
# 设计取向：
#  - **不按固定周期重启**，按内核池阈值触发——内存健康时不打扰；
#  - 只在时间窗内执行（默认每天 03:00–05:00 低峰），窗外只记日志；
#  - 同一「重启事件」只触发一次（按池涨破阈值的日期去重），避免反复重启；
#  - 重启前先让 MemGuard 退出并记录现场（池值、Top 进程），便于事后归因；
#  - 提供 -Force 与 -DryRun，方便手动演练与试跑。
#
# 用法（管理员 PowerShell）：
#   pwsh -File .\reboot_guard.ps1 -Install          # 安装每日 03:30 的计划任务
#   pwsh -File .\reboot_guard.ps1 -DryRun           # 只报告，不重启、不装任务
#   pwsh -File .\reboot_guard.ps1 -Force -WindowStart 02:00 -WindowEnd 04:00
#
[CmdletBinding()]
param(
    [int]$ThresholdGB = 6,          # 池合计超过这个值才考虑重启
    [int]$WindowStart = 3,          # 允许重启的时间窗起（小时，24 小时制）
    [int]$WindowEnd = 5,            # 允许重启的时间窗止（小时）
    [switch]$Force,                 # 忽略阈值与时间窗，强制走一次
    [switch]$DryRun,                # 只输出将要做什么，不改任何状态
    [switch]$Install,               # 安装计划任务（每天 WindowStart 点执行一次）
    [switch]$Uninstall,             # 卸载计划任务
    [string]$TaskName = 'MemGuard-RebootGuard'
)

$ErrorActionPreference = 'Stop'

$stateDir = Join-Path $env:ProgramData 'MemGuard'
$stateFile = Join-Path $stateDir 'reboot_guard_state.json'
$logFile = Join-Path $stateDir 'reboot_guard.log'

function Write-GuardLog([string]$Message) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Write-Host $line
    try {
        if (-not (Test-Path -LiteralPath $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        }
        Add-Content -LiteralPath $logFile -Value $line -Encoding UTF8
    }
    catch {
        Write-Host ("  (日志写入失败: {0})" -f $_.Exception.Message)
    }
}

function Get-PoolState {
    $perf = Get-CimInstance Win32_PerfRawData_PerfOS_Memory
    $os = Get-CimInstance Win32_OperatingSystem
    [pscustomobject]@{
        PagedGB    = [math]::Round($perf.PoolPagedBytes / 1GB, 2)
        NonpagedGB = [math]::Round($perf.PoolNonpagedBytes / 1GB, 2)
        TotalGB    = [math]::Round(($perf.PoolPagedBytes + $perf.PoolNonpagedBytes) / 1GB, 2)
        AvailGB    = [math]::Round($os.FreePhysicalMemory / 1MB, 2)
        CommitGB   = [math]::Round(($os.TotalVirtualMemorySize - $os.FreeVirtualMemory) / 1MB, 2)
        UptimeH    = [math]::Round(((Get-Date) - $os.LastBootUpTime).TotalHours, 1)
    }
}

function Read-GuardState {
    if (Test-Path -LiteralPath $stateFile) {
        try { return (Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json) }
        catch { return $null }
    }
    return $null
}

function Write-GuardState($State) {
    if (-not (Test-Path -LiteralPath $stateDir)) {
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
    }
    $State | ConvertTo-Json -Compress | Set-Content -LiteralPath $stateFile -Encoding UTF8
}

# ---------------------------------------------------------------- 权限
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

# ---------------------------------------------------------------- 安装 / 卸载任务
if ($Install -or $Uninstall) {
    if (-not $isAdmin) {
        Write-GuardLog '需要管理员权限：请以管理员身份运行。'
        exit 1
    }
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($Uninstall) {
        if ($existing) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-GuardLog ("已卸载计划任务 {0}" -f $TaskName)
        }
        else {
            Write-GuardLog ("计划任务 {0} 不存在，无需卸载" -f $TaskName)
        }
        exit 0
    }
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    $action = New-ScheduledTaskAction -Execute 'pwsh.exe' `
        -Argument ('-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $PSCommandPath)
    $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($WindowStart))
    $principalTask = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Principal $principalTask -Settings $settings -Description `
        '内核池超阈值时在低峰期自动重启（默认 03:00-05:00，阈值 6GB）' | Out-Null
    Write-GuardLog ("已安装计划任务 {0}：每天 {1}:00 执行，池阈值 {2}GB" -f $TaskName,$WindowStart,$ThresholdGB)
    Write-GuardLog '  状态与日志：%ProgramData%\MemGuard\reboot_guard.log'
    exit 0
}

# ---------------------------------------------------------------- 主流程
$state = Get-PoolState
$nowHour = (Get-Date).Hour
$inWindow = ($nowHour -ge $WindowStart -and $nowHour -lt $WindowEnd)
$guard = Read-GuardState
$today = (Get-Date -Format 'yyyy-MM-dd')

Write-GuardLog ("池 {0}GB（分页 {1} / 非分页 {2}），可用 {3}GB，提交 {4}GB，已运行 {5}h" -f `
    $state.TotalGB,$state.PagedGB,$state.NonpagedGB,$state.AvailGB,$state.CommitGB,$state.UptimeH)

if ($DryRun) {
    Write-GuardLog '【DryRun】不执行任何改动。当前判定：'
    Write-GuardLog ("  阈值 {0}GB → {1}；当前时间 {2} 点，在窗口 [{3},{4}) → {5}" -f `
        $ThresholdGB, $(if ($state.TotalGB -ge $ThresholdGB) { '已超阈值' } else { '未超阈值' }), `
        $nowHour, $WindowStart, $WindowEnd, $(if ($inWindow) { '窗口内' } else { '窗口外' }))
    if ($guard) {
        Write-GuardLog ("  上次记录：{0}" -f ($guard | ConvertTo-Json -Compress))
    }
    exit 0
}

if (-not $Force) {
    if ($state.TotalGB -lt $ThresholdGB) {
        Write-GuardLog ("池未达阈值（{0}GB < {1}GB），不重启。" -f $state.TotalGB,$ThresholdGB)
        exit 0
    }
    if (-not $inWindow) {
        Write-GuardLog ("当前 {0} 点不在重启窗口 [{1},{2})，本轮不重启（池已达 {3}GB，请择机手动重启）。" -f `
            $nowHour,$WindowStart,$WindowEnd,$state.TotalGB)
        exit 0
    }
    if ($guard -and $guard.lastRebootDate -eq $today) {
        Write-GuardLog ("今天已因池超阈值重启过一次（{0}），不重复重启。" -f $guard.lastRebootDate)
        exit 0
    }
}

if (-not $isAdmin) {
    Write-GuardLog '需要管理员权限才能重启，已跳过。'
    exit 1
}

# 重启前留一份现场，便于事后归因
Write-GuardLog '记录重启前现场（Top 10 进程）…'
try {
    $top = Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 10 |
        ForEach-Object { "{0}={1:N0}MB" -f $_.ProcessName, ($_.WorkingSet64 / 1MB) }
    Write-GuardLog ("  " + ($top -join '  '))
}
catch {
    Write-GuardLog ('  采集失败: {0}' -f $_.Exception.Message)
}

# 让 MemGuard 先退出（走它自己的退出链，避免自替换残留）
try {
    $procs = Get-Process -Name 'mem_guard' -ErrorAction SilentlyContinue
    foreach ($p in $procs) {
        $null = $p.CloseMainWindow()
    }
    Start-Sleep -Seconds 3
    Get-Process -Name 'mem_guard' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-GuardLog '已结束 MemGuard 进程。'
}
catch {
    Write-GuardLog ('结束 MemGuard 失败（不阻断重启）: {0}' -f $_.Exception.Message)
}

Write-GuardLog ("触发重启：{0} 秒后关机重启（shutdown /r /t 30），原因：内核池 {1}GB 超阈值" -f 30,$state.TotalGB)
Write-GuardState @{
    lastRebootDate   = $today
    lastRebootTime   = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    poolTotalGB      = $state.TotalGB
    poolPagedGB      = $state.PagedGB
    poolNonpagedGB   = $state.NonpagedGB
    thresholdGB      = $ThresholdGB
    uptimeHoursAtReboot = $state.UptimeH
}

Start-Sleep -Seconds 30
$reason = "MemGuard: kernel pool $($state.TotalGB)GB over threshold"
shutdown.exe /r /t 30 /c $reason
exit 0
