# 内核池归因探测（需要管理员）。
#
# 背景：内核分页池 / 非分页池只能由驱动释放，用户态清理动不了。
# 免重启的唯一合法路径是把「可卸载」的驱动停掉再看池是否回落；
# Boot/System 启动的驱动（WdFilter、XunYouFilter、VBoxSup、NeSigVerify…）
# 运行时无法卸载，只能重启。
#
# 本脚本只做 stop → 等待 → 采样 → start，不改启动类型，不删驱动。
# 每个候选都会恢复原状；中途失败也会在 finally 里尝试恢复。
#
# 用法（管理员 PowerShell）：
#   pwsh -File .\pool_probe.ps1
#   pwsh -File .\pool_probe.ps1 -IncludeUnionFS -DisableCompression

param(
    [switch]$IncludeUnionFS,
    [switch]$DisableCompression,
    [int]$WaitSeconds = 8
)

$ErrorActionPreference = 'Stop'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host '需要管理员权限：请以管理员身份运行 PowerShell 后重试。' -ForegroundColor Red
    exit 1
}

function Get-PoolSnapshot {
    $perf = Get-CimInstance Win32_PerfRawData_PerfOS_Memory
    $os = Get-CimInstance Win32_OperatingSystem
    [pscustomobject]@{
        PagedMB    = [math]::Round($perf.PoolPagedBytes / 1MB, 1)
        NonpagedMB = [math]::Round($perf.PoolNonpagedBytes / 1MB, 1)
        TotalMB    = [math]::Round(($perf.PoolPagedBytes + $perf.PoolNonpagedBytes) / 1MB, 1)
        AvailMB    = [math]::Round($os.FreePhysicalMemory / 1KB, 1)
    }
}

function Show-Pool([string]$Label, $s) {
    Write-Host ("{0,-18} 分页 {1,8:N0}MB  非分页 {2,7:N0}MB  合计 {3,8:N0}MB  可用 {4,8:N0}MB" -f `
        $Label, $s.PagedMB, $s.NonpagedMB, $s.TotalMB, $s.AvailMB)
}

$candidates = @('XLWFP', 'wtd', 'nevaudio', 'VBoxNetAdp')
if ($IncludeUnionFS) { $candidates += 'UnionFS' }

$base = Get-PoolSnapshot
Write-Host '=== 基线 ==='
Show-Pool 'baseline' $base
Write-Host ''

$results = @()
foreach ($name in $candidates) {
    $drv = Get-CimInstance Win32_SystemDriver -Filter ("Name = '" + $name + "'") -ErrorAction SilentlyContinue
    if (-not $drv) {
        Write-Host ("[skip] {0}: 未安装" -f $name); continue
    }
    if ($drv.State -ne 'Running') {
        Write-Host ("[skip] {0}: 未运行（{1}）" -f $name, $drv.State); continue
    }
    if ($drv.StartMode -in @('Boot', 'System')) {
        Write-Host ("[skip] {0}: {1} 启动，运行时不可卸载（只能重启）" -f $name, $drv.StartMode)
        continue
    }

    Write-Host ("--- 测试 {0} (start={1}) ---" -f $name, $drv.StartMode)
    $before = Get-PoolSnapshot
    $stopped = $false
    try {
        sc.exe stop $name | Out-Null
        $deadline = (Get-Date).AddSeconds($WaitSeconds)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 1
            $now = Get-CimInstance Win32_SystemDriver -Filter ("Name = '" + $name + "'")
            if ($now.State -ne 'Running') { $stopped = $true; break }
        }
        if (-not $stopped) {
            Write-Host ("[warn] {0} 未能停止（可能被占用或不可卸载）" -f $name)
            continue
        }
        Start-Sleep -Seconds 2
        $after = Get-PoolSnapshot
        Show-Pool ($name + ' 停止后') $after
        $delta = [math]::Round($after.TotalMB - $before.TotalMB, 1)
        Write-Host ("       池变化: {0,8:N1}MB" -f $delta)
        $results += [pscustomobject]@{ Driver = $name; PoolDeltaMB = $delta; AvailDeltaMB = [math]::Round($after.AvailMB - $before.AvailMB, 1) }
    }
    catch {
        Write-Host ("[error] {0}: {1}" -f $name, $_.Exception.Message)
    }
    finally {
        if ($stopped) {
            sc.exe start $name | Out-Null
            Start-Sleep -Seconds 2
            $restored = Get-CimInstance Win32_SystemDriver -Filter ("Name = '" + $name + "'")
            Write-Host ("       已恢复: {0}" -f $restored.State)
        }
    }
}

if ($DisableCompression) {
    Write-Host ''
    Write-Host '--- 测试关闭内存压缩（Disable-MMAgent -MemoryCompression）---'
    $before = Get-PoolSnapshot
    try {
        Disable-MMAgent -MemoryCompression -ErrorAction Stop
        Start-Sleep -Seconds 10
        $after = Get-PoolSnapshot
        Show-Pool '压缩关闭后' $after
        Write-Host ("       可用内存变化: {0:N0}MB" -f ($after.AvailMB - $before.AvailMB))
        Write-Host '       如需恢复：Enable-MMAgent -MemoryCompression'
    }
    catch {
        Write-Host ("[error] 关闭内存压缩失败: {0}" -f $_.Exception.Message)
    }
}

Write-Host ''
Write-Host '=== 结果 ==='
if ($results.Count -eq 0) {
    Write-Host '没有可测驱动（全部不可卸载或未运行）。'
}
else {
    $results | Sort-Object PoolDeltaMB | Format-Table -AutoSize
    $best = $results | Sort-Object PoolDeltaMB | Select-Object -First 1
    if ($best.PoolDeltaMB -le -300) {
        Write-Host ("持池嫌疑最大: {0}（停用后池减少 {1:N0}MB）" -f $best.Driver, -$best.PoolDeltaMB) -ForegroundColor Yellow
    }
    else {
        Write-Host '没有任何可卸载驱动释放出显著池内存 —— 说明池由 System/Boot 启动的驱动持有，只能重启回收。'
    }
}
