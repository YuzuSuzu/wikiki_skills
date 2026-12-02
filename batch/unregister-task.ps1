# batch/unregister-task.ps1
# タスクスケジューラから「WikiSkill Weekly」を外す。-WhatIf を付けると、何もせずに内容だけ表示する。
[CmdletBinding(SupportsShouldProcess = $true)]
param()
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$TaskName = 'WikiSkill Weekly'
if (-not $PSCmdlet.ShouldProcess($TaskName, 'タスクスケジューラから外す')) {
    Write-Output "タスク「$TaskName」を外します（-WhatIf のため、何もしていません）"
    return
}
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Output "タスク「$TaskName」は登録されていません"
    return
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Output "タスク「$TaskName」を外しました"
