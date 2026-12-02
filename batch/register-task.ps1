# batch/register-task.ps1
# タスクスケジューラに「WikiSkill Weekly」を登録する（毎週月曜 13:30。PC が切れていたら次の起動時）。
# 登録の実行は利用者の承認後に行う。-WhatIf を付けると、登録内容を表示するだけで何も登録しない。
#   時刻は -At で変えられる（例: -At '20:00'）。ほかの定期タスクと重ならない時刻にする。
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$At = '13:30',
    [ValidateSet('auto', 'claude', 'codex')][string]$Engine = 'auto'
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$TaskName = 'WikiSkill Weekly'
$Repo = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $PSScriptRoot 'run-weekly.ps1'
$Argument = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`" -Engine $Engine"
$User = "$env:USERDOMAIN\$env:USERNAME"
$Description = 'Claude Code と Codex の利用ログからスキルのパターンを Wiki に貯め、修正案を出す（wikiskill）'

$plan = @(
    "タスク名: $TaskName",
    "実行: powershell.exe $Argument",
    "作業フォルダ: $Repo",
    "起動: 毎週 月曜 $At",
    "実行するユーザー: $User（ログオン中のみ・権限は Limited）",
    '設定: 逃した起動は次の機会に実行（StartWhenAvailable）・2 時間で打ち切り・二重起動なし（IgnoreNew）・バッテリーでも動く',
    "説明: $Description"
)

if (-not $PSCmdlet.ShouldProcess($TaskName, 'タスクスケジューラに登録する')) {
    Write-Output '次の内容で登録します（-WhatIf のため、何も登録していません）:'
    $plan | ForEach-Object { Write-Output "  $_" }
    return
}

$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $Argument -WorkingDirectory $Repo
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At $At
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description $Description -Force | Out-Null
Write-Output '登録しました:'
$plan | ForEach-Object { Write-Output "  $_" }
Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo | Select-Object TaskName, NextRunTime
