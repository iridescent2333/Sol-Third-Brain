<#
Update the existing Third Brain task. The original XML remains in the ignored local workspace.
#>
param(
    [string]$Pythonw = (Join-Path $env:LOCALAPPDATA 'Programs/Python/Python312/pythonw.exe')
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$name = 'Sol Third Brain Bili Noon Knowledge'
$task = Get-ScheduledTask -TaskName $name -TaskPath '\'
if ($task.State -eq 'Running') {
    throw '中午任务正在运行，等待自然结束后再更新。'
}
$triggers = @($task.Triggers)
if ($triggers.Count -ne 1 -or $triggers[0].DaysInterval -ne 1 -or
    $triggers[0].StartBoundary -notmatch 'T12:00:00\+08:00$' -or
    $task.Principal.LogonType -ne 'Interactive' -or $task.Principal.RunLevel -ne 'Limited') {
    throw '现有任务的北京时间触发器或用户权限与预期不符。'
}
$runner = Join-Path $root 'scripts/bili_noon.py'
if (-not (Test-Path -LiteralPath $Pythonw -PathType Leaf) -or
    -not (Test-Path -LiteralPath $runner -PathType Leaf)) {
    throw '缺少无控制台 Python 启动器或第三大脑运行脚本。'
}
$backup = Join-Path $root '仅本机/bilibili/vnext-baseline'
New-Item -ItemType Directory -Path $backup -Force | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$xml = Join-Path $backup "noon-before-$stamp.xml"
Export-ScheduledTask -TaskName $name -TaskPath '\' |
    Set-Content -LiteralPath $xml -Encoding Unicode

$action = New-ScheduledTaskAction -Execute $Pythonw -Argument ('-B -X utf8 "' + $runner + '"') -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 32)
Set-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Settings $settings | Out-Null
[pscustomobject]@{
    TaskName = $name
    Trigger = $triggers[0].StartBoundary
    Backup = $xml
}
