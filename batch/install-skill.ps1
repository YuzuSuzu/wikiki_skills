# batch/install-skill.ps1
# 対話用スキル（skill/wikiskill）を、Claude Code と Codex の両方の置き場へ入れる。
# -WhatIf を付けると、何もせずに写す先だけ表示する。置き場が無いエージェントはとばす。
#   -Agent both|claude|codex  入れる先（既定は both。片方だけ使うなら claude か codex）
#   -Destinations <フォルダ>   置き場を直接指定する（指定すると -Agent より優先）
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateSet('both', 'claude', 'codex')][string]$Agent = 'both',
    [string[]]$Destinations
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if (-not $Destinations) {
    $Roots = @{
        claude = (Join-Path $env:USERPROFILE '.claude\skills')
        codex  = (Join-Path $env:USERPROFILE '.codex\skills')
    }
    $Destinations = if ($Agent -eq 'both') { @($Roots['claude'], $Roots['codex']) } else { @($Roots[$Agent]) }
}

$Source = Join-Path (Split-Path -Parent $PSScriptRoot) 'skill\wikiskill'
if (-not (Test-Path (Join-Path $Source 'SKILL.md'))) { throw "スキルの元がありません: $Source" }

foreach ($root in $Destinations) {
    $dest = Join-Path $root 'wikiskill'
    if (-not (Test-Path $root)) {
        Write-Output "置き場がありません（とばします）: $root"
        continue
    }
    if ($PSCmdlet.ShouldProcess($dest, "skill\wikiskill を写す")) {
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        Copy-Item -Path (Join-Path $Source '*') -Destination $dest -Recurse -Force
        Write-Output "入れました: $dest"
    } else {
        Write-Output "写す先: $dest（-WhatIf のため、何もしていません）"
    }
}
Write-Output 'スキルの置き場が git 管理下なら、未コミットの変更が出ます（コミットと push はしていません）。'
